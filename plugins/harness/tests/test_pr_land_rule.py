"""harness-pr land needs a check that really ran (#840): at least one check run at the head that ended with SUCCESS.

A commit status alone (any session with the owner's login can post one), only skipped or neutral runs, or no check at
all refuses before the merge: exit 1 (`refused` with --json), saying that no check ran and that the owner can merge by
hand. No flag turns the rule off, and a pull request that is already merged is still finished.

Kept where they are: a failed or a running check stops the land although another run succeeded (test_pr_land.py,
LandRefusals; test_pr_finish_evidence.py for the --json outcomes), and the checks of a merge of main that --catch-up
pushed (test_pr_land_catchup.py).

Run: python3 -m unittest discover -s plugins/harness/tests -p test_pr_land_rule.py -v
"""

from __future__ import annotations

import json
import os
import unittest

import pr_support
from pr_support import *  # noqa: F401,F403

RAN = check_run("verify")
SKIPPED = check_run("docs", conclusion="SKIPPED")
NEUTRAL = check_run("coverage", conclusion="NEUTRAL")
STATUS = status_context("verify", "SUCCESS")        # named as the real check is: only its kind tells them apart
NO_REAL_CHECK = [("no checks", []), ("one green status", [STATUS]), ("only a skipped run", [SKIPPED]),
                 ("only a neutral run", [NEUTRAL]), ("a skipped run beside a green status", [SKIPPED, STATUS])]
# A wait that does not give up by itself ends here (exit 8), not after the default 20 minutes.
CATCH_UP = ("--catch-up", "--timeout", "20")
LOOP = (*CATCH_UP, "--loop")


def setUpModule():
    pr_support.setUpModule()


def tearDownModule():
    pr_support.tearDownModule()


class LandRule(LandBase):
    def land(self, *flags, checks=None, views=None, reviews=(), state="OPEN"):
        """`harness-pr land 34 <flags>` of a head level with main. `checks`: the head's statusCheckRollup; or `views`:
        one rollup for each view of the PR, the last repeating."""
        head = self.fixture_branch_head
        shown = [land_view(headRefOid=head, statusCheckRollup=rollup, state=state)
                 for rollup in ([checks] if views is None else views)]
        self.scenario(self.land_calls(views=shown, reviews=reviews_at_head(reviews, head)))
        return self.pr("land", "34", *flags, cwd=self.main)

    def merge_calls(self):
        return [a for a in self.gh_argv() if a[:2] == ["pr", "merge"]]

    def assertLanded(self, p):
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertNotIn("Traceback", p.stderr)
        self.assertMergedAt(self.fixture_branch_head)
        self.assertFinished()

    def assertFinished(self):
        self.assertFalse(os.path.exists(self.wt), "the worktree should be removed")
        self.assertIn(["close", "12", "--repo", self.main], self.stub_calls("harness-board"))

    def assertNothingChanged(self):
        self.assertEqual(self.merge_calls(), [])
        self.assertEqual([a for a in self.stub_calls("harness-board") if a[:1] != ["show"]], [])
        self.assertEqual(self.dispatches(), [])
        self.assertTrue(os.path.isdir(self.wt), "the worktree should be kept")
        self.assertTrue(self.branch_exists())

    def assertRefused(self, p):
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertNotIn("Traceback", p.stderr)
        self.assertSaysNoCheckRan(p.stderr)
        self.assertNothingChanged()

    def test_a_land_needs_a_successful_check_run(self):
        """Whatever the flags, a head without a successful check run is refused and stays as it was; the same head
        lands once one check run succeeded."""
        for name, checks in NO_REAL_CHECK:
            for flags in ((), ("--loop",), CATCH_UP, LOOP):
                with self.subTest(name, flags=flags):
                    self.assertRefused(self.land(*flags, checks=checks))
        for flags in ((), LOOP):
            with self.subTest("one successful run", flags=flags):
                self.assertLanded(self.land(*flags, checks=[RAN]))
                self.fresh_repos()

    def test_a_success_beside_a_skipped_run_lands(self):
        """One check run that succeeded is enough beside entries that prove nothing, wherever it is in the list."""
        for name, checks in (("a skipped run", [SKIPPED, RAN]), ("a green status", [STATUS, RAN])):
            with self.subTest(name):
                self.assertLanded(self.land(checks=checks))
                self.fresh_repos()

    def test_the_json_outcome_without_a_check_is_refused(self):
        for name, checks in NO_REAL_CHECK:
            for flags in (("--json",), (*LOOP, "--json")):
                with self.subTest(name, flags=flags):
                    p = self.land(*flags, checks=checks)
                    self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
                    data = json.loads(p.stdout)
                    self.assertEqual((data["outcome"], data["merged"]), ("refused", False), data)
                    self.assertSaysNoCheckRan(data["reason"])
                    self.assertNothingChanged()

    def test_catch_up_waits_for_a_check_and_then_refuses(self):
        """With nothing to push, --catch-up gives a check the short grace to register: it merges only after the view
        that shows the successful run, and refuses when none ever comes. A run that is queued alone is waited for,
        not refused for having no success yet."""
        queued = check_run("verify", status="QUEUED", conclusion="")
        for name, views in (("no checks for two polls", [[], [], [RAN]]),
                            ("only a green status for two polls", [[STATUS], [STATUS], [STATUS, RAN]]),
                            ("its only run queued for two polls", [[queued], [queued], [RAN]])):
            with self.subTest(name):
                self.assertLanded(self.land(*CATCH_UP, views=views))
                before = self.gh_argv()[:self.gh_argv().index(self.merge_calls()[0])]
                looks = [a for a in before if a[:2] == ["pr", "view"] and LAND_FIELDS in a]
                self.assertGreaterEqual(len(looks), len(views), "merged before the check was seen")
                self.fresh_repos()
        with self.subTest("no check ever"):
            self.assertRefused(self.land(*CATCH_UP, views=[[]]))

    def test_accept_findings_does_not_replace_a_check(self):
        """Without a check: refused with and without --accept-findings, and with the high finding it accepts. The same
        accepted finding lands once a check run succeeded."""
        finding = [harness_review(101, at(10), inline=[FROBS])]
        for flags, reviews in (((), ()), (("--accept-findings",), ()), (("--accept-findings",), finding),
                               (("--accept-findings", *CATCH_UP), finding)):
            with self.subTest(flags=flags, findings=len(reviews)):
                self.assertRefused(self.land(*flags, checks=[], reviews=reviews))
        with self.subTest("the finding accepted, a check run succeeded"):
            self.assertLanded(self.land("--accept-findings", checks=[RAN], reviews=finding))

    def test_a_merged_pr_without_a_check_is_still_finished(self):
        """The rule is about merging: what is already merged gets its cleanup and its ticket closed, no second merge."""
        for name, checks, flags in (("no checks", [], ()), ("one green status", [STATUS], LOOP)):
            with self.subTest(name, flags=flags):
                p = self.land(*flags, checks=checks, state="MERGED")
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                self.assertEqual(self.merge_calls(), [])
                self.assertFinished()
                self.fresh_repos()


if __name__ == "__main__":
    unittest.main()
