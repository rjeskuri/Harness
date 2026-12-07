"""harness-gpt council (#664): the default round stays one blind round, and a completed round allows at most one
short anonymous cross-examination, only on a recorded material disagreement or an explicit owner request.

The contract this module pins (fixtures: gpt_council_support's CouncilFixture):

  harness-gpt council --run ID --cross-examine --questions-file Q [--repo R] --json
    ID is the `run` of a completed round-one report of this repository; the round's own record keeps its advice,
    members and pinned input digests, outside the checkout.
    Q is JSON: {"trigger": "material_disagreement" | "explicit_request",
                "reason": the disagreement the host judged material, or the owner's request (non-empty; kept local),
                "questions": [1 to 5 strings of at most 1,000 characters],
                "excerpts": [{"run": a participant's run in that round, "quote": a verbatim substring of that run's
                              advice, at most 1,000 characters}]}
    Anything else (another trigger such as a size or risk hint, an empty reason, a quote the run never wrote, a run
    of another council, an over-long quote or question, an unknown ID) exits 1 with nothing on stdout and nothing
    started. Every recipient (a round-one participant) is rechecked for consent and holds; one that fails is skipped
    with that reason. An excerpt with a secret-shaped value or a reference to a path the project now declares
    sensitive is withheld from everyone; the rest goes ahead.
    Every recipient gets the same brief.txt (the questions and the delivered excerpts under anonymous labels: no
    member, provider or model name, no member run ID, no unquoted advice, not the host's reason) over the round-one
    manifest, evidence and sources, byte for byte.
    The report: run, head, complete, trigger, reason, input_digests {brief_sha256, manifest_sha256, evidence_sha256},
      excerpts [{label, member, run}] (delivered, local provenance), withheld [{member, run, reason}],
      participants [{member, model, run}], skipped [{member, reason}], advice [{member, model, run, text}],
      unresolved [{question}] (every question, still the owner's decision): no vote, majority or consensus.
    One cross-examination per round: the same request again prints the recorded report without a model call, a
    different one exits 1, and a retry of one that never finished starts nothing and does not report success.
"""
from __future__ import annotations

import json
import subprocess
import sys

from gpt_council_support import (DIGESTS, MEMBERS, MODEL_OF, PLANNING_MODEL, QUESTION, REPLY_OF, CouncilFixture,
                                 digest)
from work_support import setUpModule, tearDownModule, wait_for

__all__ = ["setUpModule", "tearDownModule"]

ROUND_KEYS = ("run", "head", "complete", "input_digests", "excerpts", "withheld", "participants", "skipped", "advice",
              "unresolved")
VOTE_KEYS = {"vote", "votes", "majority", "consensus", "quorum", "verdict", "winner", "tally", "plan", "epic", "tasks"}
# What would attribute an excerpt: member, provider and model names (the run IDs are checked per test).
ATTRIBUTION = ("claude", "codex", "gemini", "fable", "astra", "gpt-6", "openai", "anthropic", PLANNING_MODEL)
SYNTHETIC_KEY = "AKIA" + "Q7R2M5K9T3W8Z4B6"  # split so this file holds no whole key

# Round one disagrees; each answer opens with a marker that names its model, which no quote includes.
DISAGREE = {"claude": "Fable advice marker: extend the one ledger exporter in place and keep its schema test.",
            "codex": "Astra advice marker: rewrite the ledger exporter behind a versioned schema.",
            "gemini": "Gemini advice marker: freeze the ledger exporter until the audit closes."}
QUOTES = {"claude": "extend the one ledger exporter in place",
          "codex": "rewrite the ledger exporter behind a versioned schema"}
UNQUOTED = ("advice marker", "keep its schema test", "freeze the ledger exporter until the audit closes")
QUESTIONS = ("Is an in-place extension or a rewrite the smaller change for this exporter?",
             "What evidence would make a versioned export schema necessary here?")
ROUND_TWO = {"claude": "Second answer one: the in-place extension is the smaller change.",
             "codex": "Second answer two: a versioned schema only pays off for outside readers.",
             "gemini": "Second answer three: either works once the readers are listed."}

LARGE_BRIEF = (QUESTION + "\nTicket labels: size:L, risk:high. A large, high-risk change: every reader of the ledger "
               "export is affected.\n" + "".join(f"Detail {i:03d}: export row {i} keeps its column order and type.\n"
                                                 for i in range(500)))


class CouncilRounds(CouncilFixture):
    # ----------------------------------------------------------- helpers
    def questions(self, name, **fields):
        path = self.root / f"{name}.json"
        path.write_text(json.dumps(fields), encoding="utf-8")
        return path

    def cross_examine(self, run, questions, *, env=None):
        p = subprocess.run([sys.executable, str(self.gpt), "council", "--run", run, "--cross-examine",
                            "--questions-file", str(questions), "--json"], cwd=self.repo, env=env or self.environment,
                           capture_output=True, text=True, timeout=240)
        self.assertNotIn("Traceback", p.stderr)
        return p

    def round_report(self, p, first):
        """The cross-examination report of round one's `first` report."""
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        report = json.loads(p.stdout)
        for key in ROUND_KEYS:
            self.assertIn(key, report)
        self.assertEqual((report["run"], report["head"], report["complete"]), (first["run"], self.head, True))
        self.assertFalse(VOTE_KEYS & set(report), "the cross-examination votes or plans")
        return report

    def runs_of(self, report):
        return {row["member"]: row["run"] for row in report["participants"]}

    def assert_anonymous(self, brief, runs):
        lowered = brief.lower()
        for name in ATTRIBUTION:
            self.assertNotIn(name, lowered, f"the cross-examination brief names {name}")
        for run in runs:
            self.assertNotIn(run, brief, "the cross-examination brief carries a member's run")

    def round_one(self, members, replies):
        self.providers(replies=replies)
        first = self.report(self.council(members))
        self.assertEqual(sorted(row["member"] for row in first["advice"]), sorted(members.split(",")))
        return first

    # ----------------------------------------------------------- tests
    def test_large_brief_does_not_start_second_round(self):
        # A size:L, risk:high brief and advice that disagrees still make exactly one blind round.
        self.discover("a_small.py", brief=LARGE_BRIEF)
        report = self.report(self.council("claude,codex,gemini"))
        self.assertEqual(sorted(row["member"] for row in report["participants"]), sorted(MEMBERS))
        self.assertEqual({row["member"]: row["text"].strip() for row in report["advice"]}, REPLY_OF)
        self.assertEqual(sorted(call["member"] for call in self.model_calls()), sorted(MEMBERS),
                         "the council made more than one call for a member")
        records = self.role_records()
        self.assertEqual(sorted(record["driver"] for record in records.values()), sorted(MEMBERS))
        for record in records.values():
            self.assertEqual(record["brief_sha256"], report["input_digests"]["brief_sha256"])
        self.assertFalse(report.get("cross_examination"), "the default council cross-examined")
        self.assert_released()

    def test_cross_examination_is_anonymous_and_once_only(self):
        self.discover("a_small.py")
        status = self.git(self.repo, "status", "--porcelain")
        first = self.round_one("claude,codex,gemini", DISAGREE)
        runs = self.runs_of(first)
        pinned = self.evidence_of(self.delivered("codex")[1])
        self.fresh_calls()
        self.providers(replies=ROUND_TWO)
        reason = ("Claude Fable says extend the exporter in place; Codex GPT-6 Astra says rewrite it behind a "
                  "versioned schema.")
        asked = self.questions("disagreement", trigger="material_disagreement", reason=reason,
                               questions=list(QUESTIONS),
                               excerpts=[{"run": runs["claude"], "quote": QUOTES["claude"]},
                                         {"run": runs["codex"], "quote": QUOTES["codex"]}])
        report = self.round_report(self.cross_examine(first["run"], asked), first)

        # One bounded round: one call per round-one member, each its own new researcher run.
        self.assertEqual(sorted(call["member"] for call in self.model_calls()), sorted(MEMBERS))
        second = self.runs_of(report)
        self.assertEqual(sorted(second), sorted(MEMBERS))
        self.assertFalse(set(second.values()) & set(runs.values()), "round two reused a round-one run")
        self.assertEqual({row["member"]: (row["model"], row["run"], row["text"].strip()) for row in report["advice"]},
                         {member: (MODEL_OF[member], second[member], ROUND_TWO[member]) for member in MEMBERS})
        self.assertEqual((report["skipped"], report["withheld"]), ([], []))
        self.assertEqual((report["trigger"], report["reason"]), ("material_disagreement", reason))
        self.assertEqual([row["question"] for row in report["unresolved"]], list(QUESTIONS))

        # The same pinned common evidence, and one anonymous brief for everyone.
        digests = report["input_digests"]
        for key in ("manifest_sha256", "evidence_sha256"):
            self.assertEqual(digests[key], first["input_digests"][key], key)
        received = {member: self.delivered(member, marker=QUESTIONS[0]) for member in MEMBERS}
        brief = received["codex"][1]["brief.txt"]
        self.assertEqual(digest(brief), digests["brief_sha256"])
        self.assertEqual(received["gemini"][1]["brief.txt"], brief)
        self.assertIn(brief.strip(), received["claude"][0])
        for member, (prompt, files) in received.items():
            self.assertEqual(self.evidence_of(files), pinned, f"{member} got other evidence than round one's")
            seen = prompt + json.dumps(files)
            for run in runs.values():
                self.assertNotIn(run, seen, f"{member} received a round-one run")
            for text in UNQUOTED:
                self.assertNotIn(text, seen, f"{member} received unquoted advice")
        records = self.role_records()
        for member, run in second.items():
            record = records[run]
            self.assertEqual((record["driver"], record["role"], record["outcome"]), (member, "researcher", "ok"))
            self.assertEqual({key: record[key] for key in DIGESTS}, {key: digests[key] for key in DIGESTS})
        for text in (*QUESTIONS, *QUOTES.values()):
            self.assertIn(text, brief)
        self.assert_anonymous(brief, runs.values())
        self.assertNotIn(reason, brief)

        # Local provenance beside the anonymous input: each delivered excerpt's label, member and run.
        excerpts = report["excerpts"]
        self.assertEqual([(row["member"], row["run"]) for row in excerpts],
                         [("claude", runs["claude"]), ("codex", runs["codex"])])
        labels = [row["label"] for row in excerpts]
        self.assertEqual(len(set(labels)), len(labels))
        for label in labels:
            self.assertTrue(isinstance(label, str) and label.strip() and label in brief, label)
            self.assert_anonymous(label, runs.values())
        self.assert_released()

        # Once only: the same request recovers the recorded report; another request starts nothing.
        known = set(records)
        self.fresh_calls()
        again = self.round_report(self.cross_examine(first["run"], asked), first)
        self.assertEqual((again["participants"], again["advice"]), (report["participants"], report["advice"]))
        other = self.questions("request", trigger="explicit_request", reason="The owner asks one more question.",
                               questions=["Which reader would break first?"], excerpts=[])
        refused = self.cross_examine(first["run"], other)
        self.assertEqual((refused.returncode, refused.stdout), (1, ""), refused.stderr)
        self.assertEqual(self.model_calls(), [], "a second invocation made a model call")
        self.assertEqual(set(self.role_records()), known, "a second invocation started a run")
        self.assertEqual(self.git(self.repo, "status", "--porcelain"), status, "the council wrote into the checkout")
        self.assert_released()

    def test_round_two_rechecks_privacy_and_consent(self):
        self.discover("a_small.py")
        replies = {"claude": "Fable advice marker: keep the exporter and add a schema compatibility test.",
                   "codex": f"Astra advice marker: rotate the export credential {SYNTHETIC_KEY} before shipping.",
                   "gemini": "Gemini advice marker: the export keys belong in private/ledger_keys.json for now."}
        quotes = {"claude": "keep the exporter and add a schema compatibility test",
                  "codex": f"rotate the export credential {SYNTHETIC_KEY}",
                  "gemini": "the export keys belong in private/ledger_keys.json"}
        first = self.round_one("claude,codex,gemini", replies)
        runs = self.runs_of(first)

        # Since round one: the project declares private/** sensitive and opts in to Gemini only (Codex's consent is
        # gone), and Claude's subscription is held.
        self.fresh_calls()
        self.providers(replies=ROUND_TWO)
        env = dict(self.environment, HARNESS_SENSITIVE_PATHS="private/**", HARNESS_GEMINI_DATA="allow")
        self.tool_json("budget", "exhaust", "subscription", "--hours", "3", "--reason", "synthetic Claude hold",
                       "--json")
        expected = {member: self.readiness(member, env=env) for member in MEMBERS}
        self.assertEqual({member: state["ready"] for member, state in expected.items()},
                         {"claude": False, "codex": False, "gemini": True})
        asked = self.questions("request", trigger="explicit_request",
                               reason="The owner asked the advisers to weigh each other's export advice.",
                               questions=[QUESTIONS[0]],
                               excerpts=[{"run": runs[member], "quote": quotes[member]} for member in MEMBERS])
        report = self.round_report(self.cross_examine(first["run"], asked, env=env), first)

        # Only the permitted member is asked, and only the clean excerpt goes.
        self.assertEqual([call["member"] for call in self.model_calls()], ["gemini"])
        self.assertEqual([c for c in self.rows(self.root / "calls") if isinstance(c, dict) and "exec" in c["args"]],
                         [], "Codex received the cross-examination after its consent was revoked")
        self.assertEqual([c for c in self.rows(self.root / "native.calls") if QUESTIONS[0] in (c.get("stdin") or "")],
                         [], "a held Claude received the cross-examination")
        self.assertEqual([row["member"] for row in report["participants"]], ["gemini"])
        self.assertEqual([(row["member"], row["text"].strip()) for row in report["advice"]],
                         [("gemini", ROUND_TWO["gemini"])])
        skipped = {row["member"]: row["reason"] for row in report["skipped"]}
        self.assertEqual(sorted(skipped), ["claude", "codex"])
        for member in skipped:
            self.assertIn(expected[member]["reason"], skipped[member], member)
        self.assertEqual([(row["member"], row["run"]) for row in report["excerpts"]], [("claude", runs["claude"])])
        withheld = {row["member"]: row for row in report["withheld"]}
        self.assertEqual(sorted(withheld), ["codex", "gemini"])
        for member, row in withheld.items():
            self.assertEqual(row["run"], runs[member])
            self.assertTrue(isinstance(row["reason"], str) and row["reason"].strip(), row)

        prompt, files = self.delivered("gemini")
        seen = prompt + json.dumps(files)
        self.assertIn(quotes["claude"], files["brief.txt"])
        self.assertIn(QUESTIONS[0], files["brief.txt"])
        for text in (SYNTHETIC_KEY, "rotate the export credential", "private/ledger_keys.json",
                     "the export keys belong in"):
            self.assertNotIn(text, seen, "a withheld excerpt reached Gemini")
        self.assert_released()

    def test_cross_examination_needs_a_trigger_and_this_rounds_bounded_excerpts(self):
        steps = " ".join(f"step {i}: keep ledger export field {i} stable." for i in range(80))
        self.discover("a_small.py")
        first = self.round_one("claude,codex", {"codex": "Astra advice marker: " + steps})
        runs = self.runs_of(first)
        foreign = self.runs_of(self.round_one("codex", {"codex": "Astra advice marker: " + steps}))
        self.assertNotEqual(foreign["codex"], runs["codex"])
        self.fresh_calls()
        known = set(self.role_records())
        valid = dict(trigger="explicit_request", reason="The owner asked the advisers to weigh each other's steps.",
                     questions=["Which of these steps does the in-place extension still need?"],
                     excerpts=[{"run": runs["claude"], "quote": "extend the one ledger exporter"},
                               {"run": runs["codex"], "quote": "step 3: keep ledger export field 3 stable."}])
        rows = (
            ("a size or risk hint is no trigger", first["run"], dict(valid, trigger="size:L")),
            ("no recorded reason", first["run"], dict(valid, reason="  ")),
            ("a quote the adviser never wrote", first["run"],
             dict(valid, excerpts=[{"run": runs["claude"], "quote": "rewrite the exporter as a new service"}])),
            ("another council's run", first["run"],
             dict(valid, excerpts=[{"run": foreign["codex"], "quote": "step 3: keep ledger export field 3 stable."}])),
            ("an excerpt over the bound", first["run"],
             dict(valid, excerpts=[{"run": runs["codex"], "quote": steps[:2500]}])),
            ("a question over the bound", first["run"],
             dict(valid, questions=["Why " + "does the ledger export need this step " * 90 + "?"])),
            ("a question naming a participant's provider", first["run"],
             dict(valid, questions=["Codex proposes a rewrite behind a versioned schema; is that smaller than "
                                    "extending in place?"])),
            ("a question quoting a round-one run", first["run"],
             dict(valid, questions=[f"Does the advice of {runs['claude']} still need the in-place extension?"])),
            ("an unknown council run", "council-00000000deadbeef", valid),
        )
        for name, run, fields in rows:
            with self.subTest(name):
                path = self.questions("refused", **fields)
                p = self.in_process(self.gpt, "council", "--run", run, "--cross-examine", "--questions-file",
                                    str(path), "--json")
                self.assertEqual((p.returncode, p.stdout), (1, ""), p.stderr)
                self.assertTrue(p.stderr.strip())
        self.assertEqual(self.model_calls(), [], "a refused cross-examination made a model call")
        self.assertEqual(set(self.role_records()), known, "a refused cross-examination started a run")

        # The refusals charged nothing: the valid request still runs its one round.
        report = self.round_report(self.cross_examine(first["run"], self.questions("valid", **valid)), first)
        self.assertEqual(sorted(call["member"] for call in self.model_calls()), ["claude", "codex"])
        self.assertEqual(sorted(row["member"] for row in report["advice"]), ["claude", "codex"])
        self.assertEqual([(row["member"], row["run"]) for row in report["excerpts"]],
                         [("claude", runs["claude"]), ("codex", runs["codex"])])
        self.assert_released()

    def test_interrupted_cross_examination_is_not_charged_again(self):
        # A host whose command timeout kills the council mid-round retries the same request.
        self.discover("a_small.py")
        first = self.round_one("claude,codex", DISAGREE)
        runs = self.runs_of(first)
        asked = self.questions("disagreement", trigger="material_disagreement", reason="The advisers disagree.",
                               questions=[QUESTIONS[0]],
                               excerpts=[{"run": runs[member], "quote": QUOTES[member]} for member in runs])
        self.fresh_calls()
        self.control(hang=True)
        before = set(self.role_records())
        council = subprocess.Popen(
            [sys.executable, str(self.gpt), "council", "--run", first["run"], "--cross-examine", "--questions-file",
             str(asked), "--json"], cwd=self.repo, env=self.environment, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, start_new_session=True)
        self.addCleanup(self.end, council)
        ready = lambda: all((self.markers / f"ready-{member}").exists() for member in runs)
        wait_for(lambda: ready() or council.poll() is not None, timeout=60)
        self.assertTrue(ready(), f"the cross-examination never reached its members (council exit {council.poll()}, "
                                 f"{council.stderr.read() if council.poll() is not None else ''})")
        council.kill()
        council.communicate(timeout=30)
        calls, started = self.model_calls(), set(self.role_records()) - before
        self.assertEqual(sorted(call["member"] for call in calls), ["claude", "codex"])

        self.control()
        retry = self.cross_examine(first["run"], asked)
        self.assertEqual(self.model_calls(), calls, "the retry charged another round")
        self.assertEqual(set(self.role_records()), before | started, "the retry started a run")
        self.assertNotEqual(retry.returncode, 0, "the retry reported an unfinished cross-examination as done")
        if retry.stdout.strip():
            self.assertIs(json.loads(retry.stdout).get("complete"), False, retry.stdout)
