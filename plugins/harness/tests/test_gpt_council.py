"""harness-gpt council (#663): one blind, concurrent planning round over one discovery bundle, from the explicitly
named, consented and available members: Claude Fable, Codex GPT-6 Astra and the verified Gemini planning model.

The native CLIs are the role tests' synthetic ones (test_work_roles_claude's CLAUDE, test_work_roles_bundles' CODEX,
test_work_roles_gemini's AGY and host CHECKER), each behind WRAPPER. The wrapper records the member's model call (a
Claude print session, a Codex tool-free app-server session (#699), an agy print), can hold the model calls at a barrier
that only concurrent starts pass, can hang with a descendant holding a lease, and can report a signed-out Claude. A
copied plugin bin (harness-gpt, harness-work and the synthetic harness-gemini) stands in for the installed one.

The report this module pins (`harness-gpt council --bundle B --members M[,M...] --json`):
  run, head, input_digests {brief_sha256, manifest_sha256, evidence_sha256} of the one common bundle every member got,
  participants [{member, model, run}], skipped [{member, reason}], advice [{member, model, run, text}],
  omitted [{path, reason}] (what the input-limit reduction left out), timing {}, usage {member: indicators or null}.
HARNESS_COUNCIL_INPUT_LIMITS (JSON, member -> bytes of the common bundle) overrides the per-provider input limits.
"""
from __future__ import annotations

import json
import signal
import subprocess
import sys

from gpt_support import (CLAUDE_ADVICE, DIGESTS, EVIDENCE, LIMITS, MARKS, MEMBERS, MODEL_OF, PEER_MARKERS, QUESTION,
                         REPLY_OF, SOURCES, CouncilFixture, digest, leaves, option)
from test_work_roles_gemini import MODELS, PLANNING_MODEL
from work_support import setUpModule, tearDownModule, wait_for

__all__ = ["setUpModule", "tearDownModule"]


class Council(CouncilFixture):
    """The council tests (#663) over the shared fixture."""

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
        brief = received["gemini"][1]["brief.txt"]   # Claude and Codex get the brief in their prompt, not as a file
        self.assertIn(QUESTION, brief)
        self.assertEqual(digest(brief), digests["brief_sha256"])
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
        self.assertEqual([(row["member"], row["model"]) for row in report["advice"]], [("codex", "gpt-6.3-astra")])
        self.assertEqual([call["member"] for call in self.model_calls()], ["codex"])
        self.assertEqual([record["driver"] for record in self.role_records().values()], ["codex"])
        self.assert_released()

    def test_council_defaults_to_uncapped_run_timeout_and_wait(self):
        self.discover("a_small.py")
        report = self.report(self.council("claude,codex,gemini"))
        self.assertEqual(len(report["participants"]), 3, report)
        records = self.role_records()
        self.assertEqual(len(records), 3)
        for rid, record in records.items():
            self.assertIsNone(record.get("run_timeout"), f"council run {rid} must default to uncapped run_timeout")
        # Also verify harness-gpt module constants are uncapped by default.
        from pathlib import Path
        gpt_src = (Path(__file__).resolve().parents[1] / "bin" / "harness-gpt").read_text(encoding="utf-8")
        self.assertIn("COUNCIL_WAIT = None", gpt_src)
        self.assertIn("TURN_TIMEOUT = None", gpt_src)
        self.assert_released()
