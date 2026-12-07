"""Main Codex finish and provider-bound subrole refusals (#659, #644), and the configured independent review that
ready, land and finish require (#658).

#658: with HARNESS_REVIEW_DRIVER set (any value, from the environment or the committed project settings; #652) the
review covering the head (the latest harness review's commit: the head itself, or a head that adds only clean merges
of main to it) must be a local round whose `primary` is an independent bundle run (#657): its family none of the
executed builder families, the providers of the ticket cache's writing-stage attempts. A legacy `--review` round, a
Claude-only or Sol-paired round, the builder's own family, the Codex checkout run, an independent round of an earlier
head and a GitHub review with no local round are not: finish answers `review` before ready, land `uncovered-review`,
ready refuses, nothing changing. A requirement no review can meet (the named reviewer is the builder's family, or the
builder is unknown) is `refused` as unavailable. Unset, blank, or HARNESS_GPT=off without it, keeps today's finish.
The gate judges recorded evidence, never a reviewer's live readiness (the fixture's Codex is not ready).
"""
import hashlib
import json
import os
import shlex

from pr_support import write
from test_work_finish import FINISH_CMD, G, HOOKS, PASSES, FinishFixture, setUpModule, tearDownModule

VENDOR = {"claude": "anthropic", "codex": "openai", "gemini": "google"}
REQUESTED = {"claude": "claude-opus-5-5", "codex": "gpt-6-astra"}
MAIN_CODEX = {"HARNESS_DRIVER": "codex", "CODEX_THREAD_ID": "fixture-main-codex"}


def primary(family, independent, bundle=True):
    """A round's `primary` as `harness-pr findings --review-run` records it (#657): a bundle run of `family`, or with
    `bundle` False the Codex checkout run of #566 (no digests, never independent)."""
    run = f"rv-{family}-{'bundle' if bundle else 'checkout'}"
    found = {"run": run, "driver": family, "family": family, "provider": VENDOR[family], "model": None,
             "requested_model": REQUESTED[family], "effort": "high", "independent": independent}
    if bundle:
        found.update(output_sha256=hashlib.sha256(f"{run} output".encode()).hexdigest(),
                     receipt_sha256=hashlib.sha256(f"{run} receipt".encode()).hexdigest())
    return found


# What a round records about its reviewer, by kind; "legacy" is a `findings --review F --model M` round (no primary).
EVIDENCE = {
    "independent codex": {"primary": primary("codex", True)},
    "independent claude": {"primary": primary("claude", True)},
    "claude bundle": {"primary": primary("claude", False)},
    "codex bundle": {"primary": primary("codex", False)},
    "codex checkout": {"primary": primary("codex", False, bundle=False)},
    "legacy": {},
    "claude-only": {"gpt_off": "HARNESS_GPT=off"},
    "sol-paired": {"reviewers": [REQUESTED["claude"], "gpt-6.2-sol"], "mode": "full"},
}


class FinishProviders(FinishFixture):
    def test_bound_claude_coder_cannot_launch_roles_or_dispatch(self):
        for command in ("command harness-work role start reviewer --ticket 12",
                        "env HARNESS_DRIVER=codex harness-work dispatch --only 12"):
            with self.subTest(command=command):
                self.assertEqual(self.claude_denials(command, cwd=self.wt), [])
                self.assertTrue(self.claude_denials(command, agent="harness:coder", cwd=self.wt))
        self.assertEqual(self.mutations(), [])

    def test_main_codex_can_finish_manual_land_and_bound_roles_cannot(self):
        self.live(labels=["manual-land"])
        before = self.origin_refs(), self.live_state(), self.git(self.wt, "status", "--porcelain")
        command = "sh -c " + shlex.quote(FINISH_CMD)
        for labels in (["manual-land"], []):
            self.hook_gh(labels)
            with self.subTest(provider="Claude", labels=labels):
                self.assertTrue(self.claude_denials(command, agent="harness:coder", cwd=self.wt))
            for role in ("coder", "reviewer"):
                with self.subTest(provider="Codex", role=role, labels=labels):
                    self.assertIsNotNone(self.codex_denial(command, role, cwd=self.wt))
            with self.subTest(provider="Gemini", labels=labels):
                # Exercise the shared guard with an adapted, bound identity. No Gemini hook is installed here.
                event = self.event(command, self.wt, agent_id="gemini-role-fixture", agent_type="harness:reviewer")
                self.assertIsNotNone(self.denial(self.run_hook(os.path.join(HOOKS, "land_owner.py"), event)))
            self.assertEqual(self.mutations(), [])
            self.assertEqual((self.origin_refs(), self.live_state(), self.git(self.wt, "status", "--porcelain")),
                             before)

        self.hook_gh(["manual-land"])
        self.assertIsNone(self.codex_denial(command, cwd=self.wt))
        self.conversation()
        self.result(self.finish(HARNESS_DRIVER="codex", CODEX_THREAD_ID="fixture-main-codex"), 9, "manual-land")
        self.assertEqual(len(self.readies()), 1)
        self.assertEqual(self.effects(), self.NOTHING)
        self.assertEqual(self.origin_refs(), before[0])
        self.assertTrue(os.path.isdir(self.wt))


class IndependentReview(FinishFixture):
    """#658: the configured independent review at ready, land and finish."""

    def built_by(self, family):
        """The ticket's tests and code attempts recorded as `family`'s (#653), the review pass as it was."""
        path = self.state_path("tickets", "12.json")
        with open(path, encoding="utf-8") as fh:
            cache = json.load(fh)
        mark = {"provider": family, "observed_model": None, **({"driver": "codex"} if family == "codex" else {})}
        cache["attempts"] = [dict(a, **mark) if a["stage"] in ("tests", "code") else dict(a) for a in PASSES]
        write(path, json.dumps(cache))

    def evidence(self, kind, k=-1):
        """The local round `k` (the latest by default) recorded with `kind`'s reviewer (EVIDENCE)."""
        rnd = self.rounds[k]
        for key in ("primary", "gpt_off", "reviewers", "fork", "mode"):
            rnd.pop(key, None)
        rnd.update(json.loads(json.dumps(EVIDENCE[kind])))
        if kind == "sol-paired":
            rnd["fork"] = self.base
        write(self.state_path("reviews", "12", "rounds.json"), json.dumps(self.rounds))

    def require_in_project(self, value):
        """HARNESS_REVIEW_DRIVER=`value` in the main checkout's committed .claude/settings.json, pushed to origin's
        main."""
        write(os.path.join(self.main, ".claude", "settings.json"),
              json.dumps({"env": {"HARNESS_TEST_CMD": "npm test", "HARNESS_REVIEW_DRIVER": value}}) + "\n")
        self.git(self.main, "commit", "-q", "-am", "Require an independent review")
        self.git(self.main, "push", "-q", "origin", "main")

    def held(self, p, outcome, refs):
        """finish stopped with `outcome` (exit 1): nothing readied, merged, commented, labelled, parked, dispatched or
        pushed, and no model launched; its document."""
        data = self.result(p, 1, outcome)
        self.assertEqual(self.mutations(), [], "no ready, merge, comment, label, park or dispatch")
        self.assertEqual(self.effects(), self.NOTHING)
        self.assertEqual(self.origin_refs(), refs, "nothing pushed")
        self.assertEqual(self.model_calls(), [])
        return data

    def test_finish_requires_configured_independent_evidence(self):
        """A Claude-built branch whose head an independent Codex bundle run reviewed lands under
        HARNESS_REVIEW_DRIVER=codex, and under `auto` when the head adds only a clean merge of main to the reviewed
        commit, though Codex is not ready now. Every substitute stops before ready with nothing changed: the review
        handoff for a legacy text round, a Claude-only round with Sol off, a Sol-paired round, a bundle run of the
        builder's own family, the Codex checkout run, the requirement read from the committed project settings, and
        an independent round of an earlier head once the head was re-reviewed by text; refused as unavailable when
        no review can meet it (HARNESS_REVIEW_DRIVER=claude for a Claude builder, or attempts that name no builder).
        harness-pr ready and land refuse a legacy round of the head themselves (land: uncovered-review) and accept
        the independent round."""
        with self.subTest("an independent review of the head"):
            self.built_by("claude")
            self.evidence("independent codex")
            self.live()
            self.conversation()
            data = self.result(self.finish(HARNESS_REVIEW_DRIVER="codex"), 0, "landed")
            self.assertEqual((data["reviewed_head"], self.live_state()["merged_head"]), (self.head0, self.head0))
            self.assertEqual(self.effects(), self.ONE_LAND)
            self.assertEqual(len(self.readies()), 1)
            self.assertEqual(self.model_calls(), [])

        with self.subTest("a clean merge of main after the independent review"):
            self.new_repos()
            self.built_by("claude")
            self.evidence("independent codex")
            self.advance_main(1)
            clean = self.merge_main_by_hand()
            self.live(checks={clean: [G]})
            self.conversation()
            data = self.result(self.finish(HARNESS_REVIEW_DRIVER="auto"), 0, "landed")
            self.assertEqual((data["observed_head"], data["reviewed_head"]), (clean, self.head0), data)
            self.assertEqual(len(self.merges()), 1)

        codex = {"HARNESS_REVIEW_DRIVER": "codex"}
        for name, env, builder, kind, outcome in (
                ("a legacy --review round", codex, "claude", "legacy", "review"),
                ("Sol off: a Claude-only round", dict(codex, HARNESS_GPT="off"), "claude", "claude-only", "review"),
                ("a Sol-paired round", codex, "claude", "sol-paired", "review"),
                ("a bundle run of the builder's family", codex, "claude", "claude bundle", "review"),
                ("the Codex checkout run", codex, "claude", "codex checkout", "review"),
                ("required by the committed project settings", {}, "claude", "legacy", "review"),
                ("an independent round of an earlier head", codex, "claude", "stale", "review"),
                ("the named reviewer is the builder's family", {"HARNESS_REVIEW_DRIVER": "claude"}, "claude",
                 "legacy", "refused"),
                ("no attempt names the builder", codex, None, "codex bundle", "refused")):
            with self.subTest(name):
                self.new_repos()
                if builder:
                    self.built_by(builder)
                head = self.head0
                if kind == "stale":
                    self.evidence("independent codex")
                    head = self.commit_on_branch({"widget.js": "module.exports = () => 2;  // fixed\n"}, "Fix it")
                    self.reviewed(head)               # the fix re-reviewed by legacy text: round 2, no primary
                else:
                    self.evidence(kind)
                if not env:
                    self.require_in_project("codex")
                self.live(checks={head: [G]})
                self.conversation()
                refs = self.origin_refs()
                data = self.held(self.finish(**env), outcome, refs)
                self.assertEqual(data["observed_head"], head, data)
                if outcome == "refused":
                    self.assertIn("unavailable", str(data["evidence"].get("reason") or "").lower(), data)

        with self.subTest("harness-pr ready and land hold the same gate"):
            self.new_repos()
            self.built_by("claude")                   # the head's round is a legacy one
            self.live()
            self.conversation()
            refs = self.origin_refs()
            p = self.pr("ready", "34", HARNESS_REVIEW_DRIVER="codex")
            self.assertNotIn("Traceback", p.stderr)
            self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
            self.live_update(draft=False)
            p = self.pr("land", "34", "--catch-up", "--loop", "--json", HARNESS_REVIEW_DRIVER="codex")
            self.assertNotIn("Traceback", p.stderr)
            self.assertEqual((p.returncode, json.loads(p.stdout or "{}").get("outcome")), (1, "uncovered-review"),
                             p.stdout + p.stderr)
            self.assertEqual(self.mutations(), [])
            self.assertEqual(self.origin_refs(), refs)

            self.evidence("independent codex")
            self.ok("ready", "34", HARNESS_REVIEW_DRIVER="codex")
            p = self.pr("land", "34", "--catch-up", "--loop", "--json", HARNESS_REVIEW_DRIVER="codex")
            self.assertEqual((p.returncode, json.loads(p.stdout or "{}").get("outcome")), (0, "landed"),
                             p.stdout + p.stderr)
            self.assertEqual((len(self.readies()), len(self.merges())), (1, 1))

    def test_claude_host_lands_a_codex_built_branch(self):
        """#660: a Claude host (HARNESS_DRIVER unset) with a Codex builder and the independent Claude reviewer it
        selected: tests and code recorded as Codex's, the head reviewed by an independent Claude bundle run. finish
        lands it, and the CI result it records takes no role run and is the Codex builder's attempt, never the
        host's."""
        self.built_by("codex")
        self.evidence("independent claude")
        self.live()
        self.conversation()
        data = self.result(self.finish(HARNESS_BUILD_DRIVER="codex", HARNESS_REVIEW_DRIVER="claude"), 0, "landed")
        self.assertEqual(data["reviewed_head"], self.head0, data)
        self.assertEqual(self.effects(), self.ONE_LAND)
        self.assertEqual(self.model_calls(), [])
        with open(self.state_path("tickets", "12.json"), encoding="utf-8") as fh:
            attempts = json.load(fh)["attempts"]
        self.assertEqual([(a["result"], a.get("provider")) for a in attempts if a["stage"] == "ci"], [("pass", "codex")])

    def test_unset_and_gpt_off_keep_legacy_finish(self):
        """Without the requirement finish is today's: unset with a legacy round and attempts that name no builder,
        HARNESS_GPT=off with a Claude-only round of a Claude-built branch, and a blank HARNESS_REVIEW_DRIVER with a
        bundle run of the builder's own family each land (exit 0), readied once, through one land."""
        for name, env, builder, kind in (("unset, a legacy round", {}, None, "legacy"),
                                         ("HARNESS_GPT=off, a Claude-only round", {"HARNESS_GPT": "off"}, "claude",
                                          "claude-only"),
                                         ("blank, the builder's family", {"HARNESS_REVIEW_DRIVER": " "}, "claude",
                                          "claude bundle")):
            with self.subTest(name):
                if builder:
                    self.new_repos()
                    self.built_by(builder)
                self.evidence(kind)
                self.live()
                self.conversation()
                data = self.result(self.finish(**env), 0, "landed")
                self.assertEqual(data["reviewed_head"], self.head0, data)
                self.assertEqual(self.effects(), self.ONE_LAND)
                self.assertEqual(len(self.readies()), 1)
                self.assertEqual(self.model_calls(), [])

    def test_manual_land_and_uncertain_head_keep_handoffs(self):
        """Manual-land: a Codex-built branch finished by the main Codex session with an independent Claude review of
        the head is readied once and exits 9 with nothing merged, parked or dispatched, again on a rerun; with a
        bundle run of the builder's own family it is the review handoff, nothing readied. Under the requirement no
        uncertain head lands: an ordinary commit after the independent review, a merge of main whose tree was
        edited, a harness review of the head with no local round (the independent round being of the earlier head)
        and an unreadable round store each stop before ready with nothing changed."""
        with self.subTest("manual-land with an independent review"):
            self.built_by("codex")
            self.evidence("independent claude")
            self.live(labels=["manual-land"])
            self.conversation()
            refs = self.origin_refs()
            for _ in range(2):
                self.result(self.finish(HARNESS_REVIEW_DRIVER="claude", **MAIN_CODEX), 9, "manual-land")
                self.assertEqual(len(self.readies()), 1, "readied once, never again")
                self.assertEqual(self.effects(), self.NOTHING)
                self.assertEqual(self.origin_refs(), refs)
                self.assertTrue(os.path.isdir(self.wt))

        with self.subTest("manual-land with a review of the builder's family"):
            self.new_repos()
            self.built_by("codex")
            self.evidence("codex bundle")
            self.live(labels=["manual-land"])
            self.conversation()
            self.held(self.finish(HARNESS_REVIEW_DRIVER="auto", **MAIN_CODEX), "review", self.origin_refs())

        for name in ("an ordinary commit after it", "a merge of main whose tree was edited",
                     "a review of the head with no local round", "an unreadable round store"):
            with self.subTest(name):
                self.new_repos()
                self.built_by("claude")
                self.evidence("independent codex")
                head = self.head0
                if name == "an ordinary commit after it":
                    head = self.commit_on_branch({"widget.js": "module.exports = () => 4;\n"}, "Tidy the widget")
                elif name == "a merge of main whose tree was edited":
                    self.advance_main(1)
                    head = self.merge_main_by_hand(edit={"widget.js": "module.exports = () => 3;\n"})
                elif name == "a review of the head with no local round":
                    head = self.commit_on_branch({"widget.js": "module.exports = () => 4;\n"}, "Tidy the widget")
                    self.reviews.append((head, ()))   # on GitHub only: the local rounds end at head0's
                else:
                    write(self.state_path("reviews", "12", "rounds.json"), '[{"round": 1, "head": ')
                self.live(checks={head: [G]})
                self.conversation()
                refs = self.origin_refs()
                p = self.finish(HARNESS_REVIEW_DRIVER="codex")
                outcome = "review"
                if name == "an unreadable round store":     # review or refused: either way it never lands
                    outcome = json.loads(p.stdout or "{}").get("outcome")
                    self.assertIn(outcome, ("review", "refused"), p.stdout + p.stderr)
                data = self.held(p, outcome, refs)
                self.assertEqual(data["observed_head"], head, data)
