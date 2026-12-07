"""harness-gpt followup (#665): a council member's conversation continues in a cmux pane only on an explicit request,
and only that member's permitted conversation over the council's pinned bundle.

The interface this module pins (`harness-gpt followup --run RUN --member claude|codex|gemini --terminal`, RUN a council
report's `run` in the current repository):
  - The council itself opens no pane. A followup opens exactly one `cmux new-split` on CMUX_WORKSPACE_ID beside
    CMUX_SURFACE_ID and prints one JSON object: run, member, continuation and, for a resumed one, conversation_id.
    continuation is "resume" when the member's own council conversation is resumed natively (Gemini: agy
    --conversation, docs/research/gemini-driver.md section 6, under the run's verified planning tuple) and "new" when
    the council turn left nothing to resume (Codex's bundle run was --ephemeral): a new bounded conversation over the same
    pinned bundle, whose later turns resume its own thread (exec resume). Claude's council run kept no session and
    Claude print-session resume is not verified, so Claude is unavailable for continuation.
  - A refusal (unknown run, no cmux workspace, a member without verified continuation, revoked consent, a hold, a
    changed execution tuple, a bundle that no longer reproduces the pinned digests) exits 1 with nothing on stdout, no
    split, no provider call and no material left. Nothing falls back to the live checkout.
  - The split's command is the pane. It reads the owner's lines until /exit or EOF, and on every turn rechecks the
    owner's text (secret-shaped or over the architect chat's 64,000-character limit: no turn), consent, the execution
    tuple and the pinned evidence, and withholds a secret-shaped answer. /exit, EOF and SIGTERM or SIGHUP release the
    material the pane owns and end the provider's whole process group.
The members are gpt_support's synthetic CLIs; the pane is run as cmux would run it, /bin/sh -c COMMAND in its own
session.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading

from gpt_support import LIMITS, MARKS, SOURCES, CouncilFixture, option
from test_work_roles_gemini import PLANNING_MODEL
from work_support import setUpModule, tearDownModule, wait_for, write

__all__ = ["setUpModule", "tearDownModule"]

AWS_KEY = "AKIA" + "Q7R2M5K9T3W8Z4B6"  # split so this file holds no whole key
OVERSIZED = "x" * 64001                # one character over the architect chat's per-message limit
THREAD = "550e8400-e29b-41d4-a716-446655440000"   # the thread every synthetic Codex exec reports
FIRST = "Followup question: which consumers read the ledger export schema?"
SECOND = "Second followup: which test pins the schema's version field?"
GEMINI_REPLY = "Gemini followup marker: the exporter and the nightly report read the schema."
CODEX_REPLY = "Codex followup marker: pin the version field in the schema test."
LEAK = "Gemini answer quoting a credential " + AWS_KEY
TAMPER = b"tampered_marker = 'changed after the council'\n"
LEGACY = "Legacy architect question: where should the ledger keep its storage?"
KEPT = {"source/a_small.py"}           # the one approved source inside every pinned bundle below


class Pane:
    """A split's --command run as the pane runs it: /bin/sh -c COMMAND in its own session, the owner's lines on stdin,
    stdout and stderr drained as they arrive."""

    def __init__(self, test, command, env):
        self.proc = subprocess.Popen(["/bin/sh", "-c", command], env=env, stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        self.streams = {"out": [], "err": []}
        self.readers = [threading.Thread(target=self.drain, args=(pipe, self.streams[name]), daemon=True)
                        for name, pipe in (("out", self.proc.stdout), ("err", self.proc.stderr))]
        for reader in self.readers:
            reader.start()
        test.addCleanup(self.kill)

    @staticmethod
    def drain(pipe, sink):
        for chunk in iter(lambda: os.read(pipe.fileno(), 65536), b""):
            sink.append(chunk)

    def out(self):
        return b"".join(self.streams["out"]).decode("utf-8", "replace")

    def err(self):
        return b"".join(self.streams["err"]).decode("utf-8", "replace")

    def send(self, line):
        try:
            self.proc.stdin.write(line.encode("utf-8") + b"\n")
            self.proc.stdin.flush()
        except BrokenPipeError:
            pass                            # the pane already ended the conversation

    def signal(self, sig):
        os.killpg(self.proc.pid, sig)

    def finish(self, timeout=60):
        """Close stdin (EOF, unless /exit came first) and wait for the pane to end; its exit code."""
        try:
            self.proc.stdin.close()
        except BrokenPipeError:
            pass
        code = self.proc.wait(timeout)
        for reader in self.readers:
            reader.join(5)
        return code

    def kill(self):
        if self.proc.poll() is None:
            try:
                os.killpg(self.proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            self.proc.wait()
        try:
            self.proc.stdin.close()
        except OSError:
            pass
        for reader, pipe in zip(self.readers, (self.proc.stdout, self.proc.stderr)):
            reader.join(5)
            if not reader.is_alive():     # a descendant still holding the pipe keeps its reader, a daemon, reading
                pipe.close()


class Followup(CouncilFixture):
    # ----------------------------------------------------------- fixtures
    def convene(self, members, *, env=None):
        """One council round over self.bundle: self.run_id, self.runs {member: role run}, self.pinned (the report's
        input digests) and self.pinned_evidence (what the council's Gemini member received), then fresh call logs."""
        report = self.report(self.council(members, env=env))
        self.run_id, self.pinned = report["run"], report["input_digests"]
        self.runs = {row["member"]: row["run"] for row in report["participants"]}
        self.assertEqual(sorted(self.runs), sorted(members.split(",")), report["skipped"])
        self.assertEqual(self.splits(), [], "the council opened a cmux pane")
        self.pinned_evidence = self.evidence_of(self.delivered("gemini")[1])
        self.assertEqual({name for name in self.pinned_evidence if name.startswith("source/")}, KEPT)
        self.fresh_calls()
        return report

    def reply(self, member, text):
        """What the member's synthetic CLI answers from now on."""
        path = self.root / ("agy-state.json" if member == "gemini" else "provider.json")
        state = json.loads(path.read_text())
        state["reply"] = text
        write(str(path), json.dumps(state))

    def splits(self):
        return [argv for argv in self.cmux_calls() if argv[:1] == ["new-split"]]

    def followup(self, member, *, run=None, env=None, in_process=True):
        args = ("followup", "--run", run or self.run_id, "--member", member, "--terminal")
        if in_process:
            return self.in_process(self.gpt, *args, env=env)
        p = subprocess.run([sys.executable, str(self.gpt), *args], cwd=self.repo, env=env or self.environment,
                           capture_output=True, text=True, timeout=120)
        self.assertNotIn("Traceback", p.stderr)
        return p

    def open_pane(self, member, *, in_process=True, env=None):
        """A followup that opens: exit 0, its JSON, exactly one new split on the caller's workspace and surface, and
        that split's pane started."""
        before = len(self.splits())
        p = self.followup(member, in_process=in_process, env=env)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        result = json.loads(p.stdout)
        self.assertEqual((result["run"], result["member"]), (self.run_id, member))
        opened = self.splits()[before:]
        self.assertEqual(len(opened), 1, f"followup {member} did not open exactly one split")
        argv = opened[0]
        self.assertEqual((option(argv, "--workspace"), option(argv, "--surface")),
                         ("workspace:fixture", "surface:fixture"), argv)
        command = option(argv, "--command")
        self.assertTrue(command, argv)
        return result, Pane(self, command, env or self.environment)

    def assert_refused(self, p, why, *, splits, calls):
        self.assertEqual((p.returncode, p.stdout), (1, ""), f"{why}: {p.stdout}{p.stderr}")
        self.assertEqual(len(self.splits()), splits, f"{why}: a refused followup opened a split")
        self.assertEqual(len(self.model_calls()), calls, f"{why}: a refused followup called a provider")

    def ended(self, pane, timeout=60):
        code = pane.finish(timeout)
        self.assertNotIn("Traceback", pane.err())
        return code

    # ----------------------------------------------------------- what happened
    @staticmethod
    def complete(path):
        """The rows fully written so far: a poll can meet the last one half written."""
        rows = []
        if path.is_file():
            for line in path.read_text(encoding="utf-8").splitlines():
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    continue
        return rows

    def agy_turns(self):
        return [row for row in self.complete(self.root / "agy.calls") if row.get("prompt") is not None]

    def codex_turns(self):
        return [row for row in self.complete(self.root / "calls") if isinstance(row, dict) and "exec" in row["args"]]

    @staticmethod
    def resumed(options):
        return options.get("conversation") or options.get("resume") or options.get("r")

    def assert_pinned(self, turn):
        """The turn saw the council's pinned bundle and nothing from the live checkout or outside the bundle."""
        files = {(name[2:] if name.startswith("./") else name): text for name, text in (turn["files"] or {}).items()}
        evidence = self.evidence_of(files)
        self.assertEqual(evidence, self.pinned_evidence, "a followup turn saw other evidence than the pinned bundle")
        self.assertEqual(evidence["manifest.json"], self.pinned["manifest_sha256"])
        self.assertEqual(evidence["evidence.json"], self.pinned["evidence_sha256"])
        seen = turn["prompt"] + json.dumps(files)
        for name in ("b_medium.py", "c_large.py"):
            self.assertNotIn(MARKS[name], seen, f"a followup turn received {name}, which the pinned bundle left out")
        self.assertFalse(Path(turn["cwd"]).resolve().is_relative_to(Path(self.repo).resolve()), turn["cwd"])

    def copies(self):
        """Every copy of the approved a_small.py under this test's folder, other than the checkout's and the caller's
        bundle's: what a followup holds of the pinned bundle."""
        source = SOURCES["a_small.py"].encode("utf-8")
        skip = (Path(self.repo).resolve(), self.bundle.resolve())
        return [path for path in self.root.rglob("a_small.py")
                if path.is_file() and not path.is_symlink() and not any(path.is_relative_to(s) for s in skip)
                and path.read_bytes() == source]

    def answered_then(self, change):
        """A Gemini followup whose first turn reaches agy; then change(), a second turn and /exit. The agy turns, after
        the pane has ended and the first turn's folder is gone."""
        self.fresh_calls()
        self.reply("gemini", GEMINI_REPLY)
        _, pane = self.open_pane("gemini")
        pane.send(FIRST)
        self.assertTrue(wait_for(lambda: len(self.agy_turns()) == 1, timeout=60), pane.err())
        cwd = self.agy_turns()[0]["cwd"]
        change()
        pane.send(SECOND)
        pane.send("/exit")
        self.ended(pane)
        self.assertFalse(Path(cwd).exists(), "the followup's material outlived the conversation")
        return self.agy_turns()

    # ----------------------------------------------------------- tests
    def test_only_explicit_member_request_opens_cmux(self):
        # The checkout holds three sources; the approved bundle only a_small.py.
        self.discover("a_small.py")
        self.convene("claude,codex,gemini")
        conversation = self.role_records()[self.runs["gemini"]].get("conversation_id")
        self.assertTrue(conversation, "the council's Gemini run recorded no conversation")

        # Gemini: its own council conversation, resumed natively in the one requested pane.
        self.reply("gemini", GEMINI_REPLY)
        result, pane = self.open_pane("gemini", in_process=False)
        self.assertEqual((result["continuation"], result["conversation_id"]), ("resume", conversation))
        pane.send(FIRST)
        pane.send("/exit")
        self.assertEqual(self.ended(pane), 0, pane.err())
        self.assertIn(GEMINI_REPLY, pane.out())
        turns = self.agy_turns()
        self.assertEqual(len(turns), 1, "one owner message, one agy turn")
        turn = turns[0]
        options = turn["options"]
        self.assertEqual((self.resumed(options), options.get("mode"), options.get("model")),
                         (conversation, "plan", PLANNING_MODEL))
        self.assertFalse({"c", "continue"} & set(options), "--continue resumes whatever conversation agy ran last")
        self.assertIn(FIRST, turn["prompt"])
        self.assert_pinned(turn)
        self.assertEqual({call["member"] for call in self.model_calls()}, {"gemini"})
        self.assertFalse(Path(turn["cwd"]).exists(), "the followup's material outlived /exit")
        self.assert_released()

        # Codex: its council run was ephemeral, so a new bounded conversation over the same pinned bundle.
        self.fresh_calls()
        self.reply("codex", CODEX_REPLY)
        result, pane = self.open_pane("codex")
        self.assertEqual(result["continuation"], "new")
        pane.send(FIRST)
        pane.send(SECOND)
        pane.send("/exit")
        self.assertEqual(self.ended(pane), 0, pane.err())
        self.assertIn(CODEX_REPLY, pane.out())
        turns = self.codex_turns()
        self.assertTrue(turns, "no Codex turn")
        self.assertNotIn("resume", turns[0]["args"], "the council's ephemeral Codex thread cannot be resumed")
        self.assertNotIn("--ephemeral", turns[0]["args"], "an ephemeral first turn leaves nothing to continue")
        asked = {question: [t for t in turns if question in t["prompt"]] for question in (FIRST, SECOND)}
        self.assertEqual([len(rows) for rows in asked.values()], [1, 1], [t["prompt"] for t in turns])
        later = asked[SECOND][0]["args"]
        self.assertIn("resume", later, "the second message started another conversation")
        self.assertEqual(later[later.index("resume") + 1], THREAD)
        for turn in turns:
            self.assertEqual(option(turn["args"], "-m") or option(turn["args"], "--model"), "gpt-6-astra")
            self.assert_pinned(turn)
        self.assertEqual({call["member"] for call in self.model_calls()}, {"codex"})
        self.assertFalse(Path(turns[0]["cwd"]).exists(), "the followup's material outlived /exit")
        self.assert_released()

        # Claude: no verified continuation, so no pane and no other provider's CLI in its place.
        self.fresh_calls()
        p = self.followup("claude")
        self.assert_refused(p, "Claude continuation", splits=2, calls=0)
        self.assertEqual([row for row in self.complete(self.root / "native.calls") if row.get("query")], [])
        self.assertEqual((self.codex_turns(), self.agy_turns()), ([], []))
        self.assert_released()
        self.assertEqual(len(self.splits()), 2, "only the two requested panes opened")

    def test_followup_rechecks_scope_and_identity(self):
        # All three sources approved; the council's Gemini limit pins a bundle of a_small.py alone. The followups run
        # without that limit setting: they reproduce the pinned bundle, never a wider one.
        self.discover(*SOURCES)
        self.convene("gemini", env=dict(self.environment, HARNESS_COUNCIL_INPUT_LIMITS=json.dumps(LIMITS)))
        settings = self.observations / "planning-settings.json"
        selection = self.observations / "planning-selection.json"
        agy, source = self.cli["gemini"], self.bundle / "source" / "a_small.py"
        saved = {path: path.read_bytes() for path in (settings, selection, agy, source)}

        def restore():
            for path, data in saved.items():
                path.write_bytes(data)
            self.verify_planning()

        def reverify(path, data):
            def change():
                path.write_bytes(data)
                self.verify_planning()
                self.assertIs(self.readiness("gemini")["ready"], True, "the changed tuple should still be ready")
            return change

        # The command exists, so each refusal below is the followup's own decision, not an argument error.
        usage = self.in_process(self.gpt, "followup", "--help")
        self.assertEqual(usage.returncode, 0, usage.stderr)
        for flag in ("--run", "--member", "--terminal"):
            self.assertIn(flag, usage.stdout)
        no_cmux = {k: v for k, v in self.environment.items() if not k.startswith("CMUX_")}
        rows = (
            ("an unknown council run", None, None, dict(run="council-" + "0" * 16)),
            ("no cmux workspace", None, None, dict(env=no_cmux)),
            ("Gemini consent revoked", None, None,
             dict(env=dict(self.environment, HARNESS_SENSITIVE_PATHS="private/**"))),
            ("a Gemini hold", lambda: self.hold("gemini"),
             lambda: self.tool_json("budget", "reset", "gemini", "--json"), {}),
            ("the planning configuration changed and re-verified",
             reverify(settings, b'{"hooks": [], "mcpServers": {"docs": {"command": "docs-server"}}}\n'), restore, {}),
            ("the planning model changed and re-verified",
             reverify(selection, json.dumps({"model": "gemini-4-hydrogen-low", "mode": "plan"}).encode()), restore, {}),
            ("agy rebuilt and re-verified", reverify(agy, saved[agy] + b"\n# rebuilt\n"), restore, {}),
            ("the approved bundle's source changed", lambda: source.write_bytes(TAMPER), restore, {}),
        )
        for index, (why, change, undo, given) in enumerate(rows):
            with self.subTest(row=why):
                splits, calls = len(self.splits()), len(self.model_calls())
                try:
                    if change:
                        change()
                    p = self.followup("gemini", in_process=index > 0, **given)
                finally:
                    if undo:
                        undo()
                self.assert_refused(p, why, splits=splits, calls=calls)
                self.assert_released()

        # The restored state opens. The owner's text is checked before each turn, the answer after it.
        self.reply("gemini", GEMINI_REPLY)
        _, pane = self.open_pane("gemini")
        pane.send("Is this key still valid: " + AWS_KEY)
        pane.send(OVERSIZED)
        pane.send(FIRST)
        self.assertTrue(wait_for(lambda: len(self.agy_turns()) == 1, timeout=60), pane.err())
        self.reply("gemini", LEAK)
        pane.send(SECOND)
        pane.send("/exit")
        self.assertEqual(self.ended(pane), 0, pane.err())
        turns = self.agy_turns()
        self.assertEqual([(FIRST in t["prompt"], SECOND in t["prompt"]) for t in turns], [(True, False), (False, True)],
                         "a secret-shaped or oversized message reached agy")
        for turn in turns:
            self.assertNotIn(AWS_KEY, turn["prompt"])
            self.assertNotIn(OVERSIZED, turn["prompt"])
            self.assert_pinned(turn)
        self.assertIn(GEMINI_REPLY, pane.out())
        self.assertNotIn(AWS_KEY, pane.out() + pane.err(), "a secret-shaped answer was shown")
        self.assertFalse(Path(turns[0]["cwd"]).exists())
        self.assert_released()

        # Between turns: a re-verified tuple, a changed copy of the pinned source or revoked consent stops the next
        # turn; tampered bytes never reach agy.
        turns = self.answered_then(reverify(settings, b'{"hooks": [{"command": "audit"}], "mcpServers": {}}\n'))
        restore()
        self.assertEqual([FIRST in t["prompt"] for t in turns], [True], "a turn ran under a changed execution tuple")
        self.assert_released()

        tampered = []

        def tamper():
            tampered.extend(self.copies())
            for path in tampered:
                path.chmod(0o600)
                path.write_bytes(TAMPER)

        turns = self.answered_then(tamper)
        self.assertTrue(tampered, "the conversation held no copy of the pinned bundle")
        self.assertIn(FIRST, turns[0]["prompt"])
        for turn in turns:
            self.assertNotIn(TAMPER.decode(), turn["prompt"] + json.dumps(turn["files"]),
                             "tampered evidence reached agy")
            self.assert_pinned(turn)
        self.assert_released()

        turns = self.answered_then(lambda: self.commit_settings({"HARNESS_SENSITIVE_PATHS": "private/**"}))
        self.assertEqual([FIRST in t["prompt"] for t in turns], [True], "a turn ran after Gemini consent was revoked")
        self.assert_released()

        # Consent restored by a later commit: the pinned bundle, not the checkout's HEAD, is the evidence, so the
        # followup opens again. Once the caller releases the bundle nothing reconstructs it from the live checkout.
        self.commit_settings({"HARNESS_SENSITIVE_PATHS": "private/**", "HARNESS_GEMINI_DATA": "allow"})
        _, pane = self.open_pane("gemini")
        self.assertEqual(self.ended(pane), 0, pane.err())
        self.assert_released()
        released = self.in_process(self.gpt, "release", "--bundle", str(self.bundle), "--json")
        self.assertEqual(released.returncode, 0, released.stderr)
        splits, calls = len(self.splits()), len(self.model_calls())
        self.assert_refused(self.followup("gemini"), "a released bundle", splits=splits, calls=calls)
        self.assertEqual([path for path in self.tool_tmp.rglob("*") if not path.is_dir()], [])

    def test_followup_cleanup_and_legacy_terminal_survive(self):
        self.discover("a_small.py")
        self.convene("gemini")

        # The standalone architect terminal keeps its split, and its pane resumes the same Codex conversation.
        codex = Path(self.root, "codex-bin", "codex")
        codex.parent.mkdir()
        codex.symlink_to(self.cli["codex"])
        env = dict(self.environment, PATH=os.pathsep.join([str(codex.parent), self.environment["PATH"]]))
        p = subprocess.run([sys.executable, str(self.gpt), "architect", "--terminal", "--brief", "Ledger storage"],
                           cwd=self.repo, env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(p.returncode, 0, p.stderr)
        opened = self.splits()
        self.assertEqual(len(opened), 1)
        self.assertEqual((option(opened[0], "--workspace"), option(opened[0], "--surface")),
                         ("workspace:fixture", "surface:fixture"))
        pane = Pane(self, option(opened[0], "--command"), env)
        pane.send(LEGACY)
        pane.send("/exit")
        self.assertEqual(self.ended(pane), 0, pane.err())
        turns = self.codex_turns()
        self.assertEqual(len(turns), 2, "the consultation, then the pane's one turn")
        last = turns[-1]["args"]
        self.assertEqual(last[last.index("resume") + 1], THREAD)
        self.assertEqual(turns[-1]["prompt"], LEGACY)
        self.assertFalse(Path(turns[-1]["cwd"]).exists(), "the architect snapshot outlived /exit")
        self.assert_released()

        # EOF after an answered turn ends the pane and releases its material.
        self.fresh_calls()
        self.reply("gemini", GEMINI_REPLY)
        _, pane = self.open_pane("gemini", in_process=False)
        pane.send(FIRST)
        self.assertTrue(wait_for(lambda: len(self.agy_turns()) == 1, timeout=60), pane.err())
        cwd = Path(self.agy_turns()[0]["cwd"])
        self.assertEqual(self.ended(pane), 0, pane.err())
        self.assertIn(GEMINI_REPLY, pane.out())
        self.assertFalse(cwd.exists(), "the followup's material outlived EOF")
        self.assert_released()

        # cmux cannot create the split: the followup fails and keeps nothing.
        self.fresh_calls()
        write(str(self.root / "cmux.exit"), "1\n")
        splits = len(self.splits())
        p = self.followup("gemini")
        (self.root / "cmux.exit").unlink()
        self.assertEqual((p.returncode, p.stdout), (1, ""), p.stderr)
        self.assertEqual(len(self.splits()), splits + 1, "the followup did not ask cmux for its split")
        self.assertEqual(self.model_calls(), [])
        self.assert_released()

        # The pane closes (SIGHUP) or is terminated mid-turn: agy's whole process group ends, even a descendant that
        # ignores both signals, and the material goes.
        for sig in (signal.SIGTERM, signal.SIGHUP):
            with self.subTest(signal=sig.name):
                self.fresh_calls()
                self.control(hang=True, stubborn=True)
                _, pane = self.open_pane("gemini")
                pane.send(FIRST)
                ready = self.markers / "ready-gemini"
                self.assertTrue(wait_for(lambda: ready.exists() or pane.proc.poll() is not None, timeout=60),
                                pane.err())
                self.assertTrue(ready.exists(), f"the agy turn never started: {pane.err()}")
                self.assertTrue(self.lease_held("gemini"))
                cwd = Path(self.model_calls()[0]["cwd"])
                pane.signal(sig)
                pane.finish(30)
                self.assertNotIn("Traceback", pane.err())
                self.assertTrue(wait_for(lambda: not self.lease_held("gemini"), timeout=5),
                                "agy's descendant outlived the pane")
                self.assertFalse(cwd.exists(), "the followup's material outlived the signal")
                self.assert_released()
        self.control()
