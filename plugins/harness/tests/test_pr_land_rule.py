"""What harness-pr land needs before it merges (merge_rule.py): a check that really ran (#840), a harness review of the
head for anything bigger than a small chore, and the owner for the paths that are his (#843).

The check: at least one check run at the head that ended with SUCCESS. A commit status alone (any session with the
owner's login can post one), only skipped or neutral runs, or no check at all refuses: exit 1, `refused` with --json.
The small chore: it closes no ticket or only chores, touches no owner path and no guard file (`**/hooks/**`,
`.githooks/**`), and changes at most 3 files and 60 lines, added plus deleted, outside tests. Everything else needs a
harness review that covers the head, else exit 1, `uncovered-review`. The owner paths: `.github/workflows/**`,
`scripts/verify.sh`, `.claude/settings.json` and the HARNESS_MANUAL_PATHS committed on main; under --loop they end the
land like the `manual-land` label, exit 9 with nothing merged, and `harness-pr ready` puts that label on the pull
request and its tickets. Every refusal says that the owner can merge by hand; a fact that cannot be read refuses and
says to retry. No flag turns a rule off, and a pull request that is already merged is still finished.

Kept where they are: a failed or a running check stops the land although another run succeeded (test_pr_land.py,
LandRefusals; test_pr_finish_evidence.py for the --json outcomes), the checks of a merge of main that --catch-up
pushed (test_pr_land_catchup.py), and which merges a review still covers (test_pr_land.py, LandAtHead).

Run: python3 -m unittest discover -s plugins/harness/tests -p test_pr_land_rule.py -v
"""

from __future__ import annotations

import json
import os
import shutil
import unittest

import pr_support
import test_pr_land  # its BranchHistory and review_of (a module: its tests run there, not here)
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
LOOP_JSON = ("--loop", "--json")

SETTINGS = ".claude/settings.json"
# What main commits: the project's own owner paths, and test patterns beside the default ones.
COMMITTED = {"HARNESS_MANUAL_PATHS": "billing/**, ops/cron.tab", "HARNESS_TEST_PATTERNS": "tests/**,checks/**"}
CHORE = {12: ["chore"]}
# 3 files and 60 lines, neither added nor deleted alone near 60; a rename is one file.
AT_THE_LIMIT = [changed_file("src/a.py", 20, 0), changed_file("src/b.py", 5, 15),
                changed_file("docs/c.md", 10, 10, was="docs/old.md")]
ONE_LINE = [changed_file("src/a.py", 1, 0)]


def setUpModule():
    pr_support.setUpModule()


def tearDownModule():
    pr_support.tearDownModule()


def settings(**env):
    return json.dumps({"env": env}) + "\n"


class LandRule(test_pr_land.BranchHistory, LandBase):
    @classmethod
    def extend_template(cls, git, origin, main, wt):
        """Main commits COMMITTED; the ticket branch starts from there and is pushed."""
        write(os.path.join(main, SETTINGS), settings(**COMMITTED))
        git(main, "add", "-A")
        git(main, "commit", "-q", "-m", "The project's settings")
        git(main, "push", "-q", "origin", "main")
        git(wt, "rebase", "-q", "origin/main")
        git(wt, "push", "-q", "origin", f"HEAD:refs/heads/{BRANCH}")
        cls.fixture_branch_head = git(wt, "rev-parse", "HEAD")

    def fresh_repos(self):
        shutil.rmtree(os.path.join(self.tmp, "elsewhere"), True)      # BranchHistory's clone of the old origin
        super().fresh_repos()

    def world(self, tickets):
        """The tickets {number: its labels} as gh has them, ahead of the conversation's own ticket #12."""
        return [fakegh.issue_entry(n, state="OPEN", title=f"Ticket {n}", labels=[*labels, "status:in-review"])
                for n, labels in tickets.items()]

    def land(self, *flags, checks=(RAN,), views=None, reviews=None, state="OPEN", files=None, tickets=None, behind=0,
             first=(), **env):
        """`harness-pr land 34 <flags>` at the ticket branch's head. `checks`: the head's statusCheckRollup, or
        `views`: one rollup for each view of the PR, the last repeating. `reviews`: a clean harness review of the head
        by default, () for none. `files`: what the PR changes (FIXTURE_A's by default). `tickets`: those it closes
        with their labels (#12, a task, by default). `behind`: how many commits of main the head lacks. `first`: gh
        answers ahead of the rest. A row after a land that merged starts from the template again."""
        if not os.path.isdir(self.wt):
            self.fresh_repos()
        head = self.landed_head = self.branch_head()
        self.tickets = {12: ["task"]} if tickets is None else tickets
        shown = [land_view(headRefOid=head, statusCheckRollup=rollup, state=state,
                           closingIssuesReferences=[{"number": n} for n in self.tickets])
                 for rollup in ([list(checks)] if views is None else views)]
        self.scenario([*first, *self.world(self.tickets), *([] if files is None else files_calls(34, files)),
                       *self.land_calls(views=shown, reviews=reviews, head=head, commits=self.pr_commits(head),
                                        behind=behind)])
        return self.pr("land", "34", *flags, cwd=self.main, **env)

    def merge_calls(self):
        return [a for a in self.gh_argv() if a[:2] == ["pr", "merge"]]

    def assertLanded(self, p):
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertNotIn("Traceback", p.stderr)
        self.assertMergedAt(self.landed_head)
        self.assertFinished()

    def assertFinished(self):
        self.assertFalse(os.path.exists(self.wt), "the worktree should be removed")
        for n in self.tickets:
            self.assertIn(["close", str(n), "--repo", self.main], self.stub_calls("harness-board"))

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

    def document(self, p, code, outcome):
        """The --json document of a land that merged and changed nothing: exit `code`, `outcome`."""
        self.assertNotIn("Traceback", p.stderr)
        self.assertEqual(p.returncode, code, p.stdout + p.stderr)
        data = json.loads(p.stdout)
        self.assertEqual((data["outcome"], data["merged"]), (outcome, False), data)
        self.assertNothingChanged()
        return data

    def assertNeedsReview(self, p):
        """Refused for want of a review that covers the head, saying so and how the owner can still merge."""
        data = self.document(p, 1, "uncovered-review")
        self.assertRegex(data["reason"], r"(?i)\breview")
        self.assertSaysByHand(data["reason"])
        return data

    def assertWaits(self, p):
        """Left to the owner as a `manual-land` PR is: exit 9, naming his command, nothing merged into main or into the
        branch and nothing pushed."""
        data = self.document(p, 9, "manual-land")
        self.assertIn("/harness:land 34", data["reason"])
        self.assertEqual([line for line in self.order() if line.split()[:1] == ["git"]
                          and {"merge", "push"} & set(line.split())], [])

    # ------------------------------------------------------------------ a check that really ran (#840)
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

    def test_a_success_beside_a_skipped_run_lands(self):
        """One check run that succeeded is enough beside entries that prove nothing, wherever it is in the list."""
        for name, checks in (("a skipped run", [SKIPPED, RAN]), ("a green status", [STATUS, RAN])):
            with self.subTest(name):
                self.assertLanded(self.land(checks=checks))

    def test_the_json_outcome_without_a_check_is_refused(self):
        for name, checks in NO_REAL_CHECK:
            for flags in (("--json",), (*LOOP, "--json")):
                with self.subTest(name, flags=flags):
                    self.assertSaysNoCheckRan(self.document(self.land(*flags, checks=checks), 1, "refused")["reason"])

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
        with self.subTest("no check ever"):
            self.assertRefused(self.land(*CATCH_UP, views=[[]]))

    def test_accept_findings_does_not_replace_a_check(self):
        """Without a check: refused with and without --accept-findings, and with the high finding it accepts. The same
        accepted finding lands once a check run succeeded."""
        finding = [test_pr_land.review_of(self.fixture_branch_head, FROBS)]
        for flags, reviews in (((), None), (("--accept-findings",), None), (("--accept-findings",), finding),
                               (("--accept-findings", *CATCH_UP), finding)):
            with self.subTest(flags=flags, finding=bool(reviews)):
                self.assertRefused(self.land(*flags, checks=[], reviews=reviews))
        with self.subTest("the finding accepted, a check run succeeded"):
            self.assertLanded(self.land("--accept-findings", checks=[RAN], reviews=finding))

    def test_a_merged_pr_is_still_finished_whatever_the_rule_says(self):
        """The rule is about merging: what is already merged gets its cleanup and its ticket closed, no second merge,
        without a check that ran, without a review of a bigger change (#843), and with an owner path in it."""
        for name, over, flags in (("no checks", {"checks": []}, ()),
                                  ("one green status", {"checks": [STATUS]}, LOOP),
                                  ("a bigger change without a review", {"reviews": ()}, ()),
                                  ("the same in the loop", {"reviews": ()}, ("--loop",)),
                                  ("an owner path without a review", {"reviews": (), "files": ["scripts/verify.sh"]},
                                   ())):
            with self.subTest(name, flags=flags):
                p = self.land(*flags, state="MERGED", **over)
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                self.assertEqual(self.merge_calls(), [])
                self.assertFinished()

    # ------------------------------------------------------------------ a review above a small chore (#843)
    def test_a_bigger_change_needs_a_review_of_the_head(self):
        """A PR that closes a task: refused without a harness review of its head, whatever the flags; a review by hand
        is none, and one of an older head covers nothing but clean merges of main after it."""
        with self.subTest("no review, in words"):
            p = self.land(reviews=())
            self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
            self.assertNotIn("Traceback", p.stderr)
            self.assertSaysByHand(p.stderr)
            self.assertNothingChanged()
        for flags in (("--json",), LOOP_JSON, (*LOOP, "--json")):
            with self.subTest("no review", flags=flags):
                self.assertIsNone(self.assertNeedsReview(self.land(*flags, reviews=()))["reviewed_head"])
        with self.subTest("only a review the owner wrote"):
            self.assertNeedsReview(self.land("--json", reviews=[owner_review(201, at(12), "LGTM")]))
        for flags in ((), LOOP):
            with self.subTest("a review of the head", flags=flags):
                self.assertLanded(self.land(*flags))
        self.fresh_repos()
        reviewed = [clean_review(self.fixture_branch_head)]
        head = self.plain_commit()
        with self.subTest("a review of an older head"):
            data = self.assertNeedsReview(self.land("--json", reviews=reviewed))
            self.assertEqual((data["head"], data["reviewed_head"]), (head, self.fixture_branch_head), data)
        self.reset_to(self.fixture_branch_head)
        self.advance_main(1)
        self.assertNotEqual(self.merge_main(), self.fixture_branch_head)
        with self.subTest("only a clean merge of main after the review"):
            self.assertLanded(self.land(reviews=reviewed))

    def test_a_small_chore_lands_without_a_review(self):
        """At the limits, 3 files and 60 lines, a chore or a PR without a ticket lands with a successful check run and
        no review; one step over any limit is refused for want of a review."""
        tests = [changed_file(f"tests/test_{k}.py", 90, 9) for k in range(4)]
        near = [changed_file("docs/hooks.md", 1, 0), changed_file("webhooks/send.py", 1, 0)]
        for name, tickets, files in (
                ("a chore at the limits", CHORE, AT_THE_LIMIT),
                ("no ticket, at the limits", {}, AT_THE_LIMIT),
                ("two chores and tests, by the patterns main commits", {12: ["chore"], 13: ["chore"]},
                 [*AT_THE_LIMIT, *tests, changed_file("checks/run.py", 300, 0)]),
                ("names that only look like a hook", CHORE, near)):
            with self.subTest(name):
                self.assertLanded(self.land(reviews=(), tickets=tickets, files=files))

        def moved(path, was):
            return [changed_file(path, 0, 0, was=was)]

        for name, tickets, files in (
                ("4 files", CHORE, [changed_file(f"src/{k}.py", 1, 0) for k in range(4)]),
                ("61 lines", CHORE, [*AT_THE_LIMIT[:2], changed_file("docs/c.md", 10, 11)]),
                ("61 lines without a ticket", {}, [changed_file("src/a.py", 30, 31)]),
                ("a bug", {12: ["bug"]}, ONE_LINE),
                ("a task", {12: ["task"]}, ONE_LINE),
                ("a chore and a bug", {12: ["chore"], 13: ["bug"]}, ONE_LINE),
                ("a ticket with both labels, which the board takes for a bug", {12: ["chore", "bug"]}, ONE_LINE),
                ("a ticket of no type", {12: []}, ONE_LINE),
                ("a hook", CHORE, [changed_file("hooks/stop.py", 1, 0)]),
                ("a hook further down", {}, [changed_file("plugins/harness/hooks/guard.py", 1, 0)]),
                ("a git hook", CHORE, [changed_file(".githooks/pre-commit", 1, 0)]),
                ("a hook moved away", CHORE, moved("lib/stop.py", "hooks/stop.py")),
                ("an owner path", CHORE, [changed_file("scripts/verify.sh", 1, 0)]),
                ("an owner path of the project", {}, [changed_file("billing/rates.py", 1, 0)])):
            with self.subTest(name):
                self.assertNeedsReview(self.land("--json", reviews=(), tickets=tickets, files=files))

    # ------------------------------------------------------------------ the owner's paths (#843)
    def test_owner_paths_wait_for_the_owner(self):
        """In the loop an owner path leaves the PR to the owner, reviewed or not, before main is merged into the
        branch; without --loop it lands as a `manual-land` PR does. Files that only tooling reads do not wait."""
        for path in (".github/workflows/ci.yml", "scripts/verify.sh", SETTINGS, "billing/rates/eu.py", "ops/cron.tab"):
            with self.subTest(path):
                self.assertWaits(self.land(*LOOP_JSON, files=["widget.py", path]))
        beyond = [f"src/part_{k:03}.py" for k in range(FILES_PAGE + 5)] + ["scripts/verify.sh"]
        for name, over in (("no review", {"reviews": (), "files": ["scripts/verify.sh"]}),
                           ("past the first page of files", {"files": beyond}),
                           ("behind main", {"files": ["scripts/verify.sh"], "behind": 2})):
            with self.subTest(name):
                self.assertWaits(self.land(*LOOP, "--json", **over))
        free = ["pyproject.toml", "package.json", "pytest.ini", "conftest.py", "tests/conftest.py", "hooks/stop.py",
                ".claude/rules/python.md", ".github/dependabot.yml", "docs/scripts/verify.sh"]
        for name, flags, files in (("no owner path", LOOP, free),
                                   ("without --loop", (), ["scripts/verify.sh", "billing/rates.py"])):
            with self.subTest(name):
                self.assertLanded(self.land(*flags, files=files))

    def test_the_owner_list_is_read_from_main(self):
        """HARNESS_MANUAL_PATHS counts as main on GitHub commits it: not as the PR, a working tree or the environment
        has it, in either direction."""
        dropped = settings(HARNESS_MANUAL_PATHS="other/**")
        wider = settings(**dict(COMMITTED, HARNESS_MANUAL_PATHS="extra/**"))
        with self.subTest("the PR takes its own path off the list"):
            self.plain_commit(dropped, SETTINGS)
            self.assertWaits(self.land(*LOOP_JSON, files=["billing/rates.py", SETTINGS]))
        self.fresh_repos()
        with self.subTest("the path is off the list in the working trees and the environment"):
            for tree in (self.main, self.wt):
                write(os.path.join(tree, SETTINGS), dropped)
            self.assertWaits(self.land(*LOOP_JSON, files=["billing/rates.py"], HARNESS_MANUAL_PATHS="other/**"))
        self.fresh_repos()
        with self.subTest("a path only a working tree and the environment list"):
            write(os.path.join(self.main, SETTINGS), wider)
            self.assertLanded(self.land("--loop", files=["extra/rates.py"], HARNESS_MANUAL_PATHS="extra/**"))
        self.fresh_repos()
        with self.subTest("a path GitHub's main lists and this checkout has not fetched"):
            clone = self.elsewhere()
            write(os.path.join(clone, SETTINGS), wider)
            self.git(clone, "commit", "-q", "-am", "The owner lists another path")
            self.git(clone, "push", "-q", "origin", "main")
            self.assertNotIn("extra/", self.git(self.main, "show", f"origin/main:{SETTINGS}"))
            self.assertWaits(self.land(*LOOP_JSON, files=["extra/rates.py"]))

    def test_a_renamed_owner_file_still_waits(self):
        """GitHub lists a moved file under its new path; the path it had counts too."""
        for path, was in (("tools/verify.sh", "scripts/verify.sh"), ("pricing/rates.py", "billing/rates.py")):
            with self.subTest(was):
                self.assertWaits(self.land(*LOOP_JSON, files=[changed_file(path, 0, 0, was=was)]))

    def test_accept_findings_does_not_override_the_rule(self):
        """--accept-findings accepts what a review found, not that there is none, that it is of an older head, or that
        the path is the owner's."""
        accept = ("--accept-findings",)
        for flags in ((), accept):
            with self.subTest("no review", flags=flags):
                self.assertNeedsReview(self.land(*flags, "--json", reviews=()))
            with self.subTest("an owner path", flags=flags):
                self.assertWaits(self.land(*flags, *LOOP_JSON, files=["scripts/verify.sh"]))
        self.fresh_repos()
        reviewed = [test_pr_land.review_of(self.fixture_branch_head, FROBS)]
        self.plain_commit()
        with self.subTest("a review of an older head", flags=accept):
            self.assertNeedsReview(self.land(*accept, "--json", reviews=reviewed))

    def test_an_unreadable_fact_refuses_and_says_to_retry(self):
        """The changed files, a ticket's type or main's settings that cannot be read: refused, never taken for a PR
        without owner paths or for a small chore."""
        files = [gate_failure({"contains": [f"{PULL}/files{query}"]}) for query in ("", "?per_page=100")]
        ticket = [gate_failure(fakegh.rest_entry("issues/12", "GET", exact=True))]
        blind = executable(os.path.join(self.tmp, "blindbin", "git"),        # git cannot read the settings of any commit
                           f'#!{SH}\ncase "$*" in *:{SETTINGS}*|*" {SETTINGS}"*)\n'
                           f'  echo "fatal: unable to read the object" >&2; exit 128;;\nesac\nexec "{GIT}" "$@"\n')
        no_git = {"PATH": os.pathsep.join([os.path.dirname(blind), self.env()["PATH"]])}
        chore = {"reviews": (), "tickets": CHORE, "files": ONE_LINE}

        def refused(*flags, **over):
            data = self.document(self.land(*flags, "--json", **over), 1, "refused")
            self.assertRegex(data["reason"], r"(?i)\bretry\b|\bagain\b")
            self.assertSaysByHand(data["reason"])

        for name, flags, over in (
                ("the files, in the loop", ("--loop",), {"first": files}),
                ("the files of a chore", (), dict(chore, first=files, files=None)),
                ("the files of a chore, --accept-findings", ("--accept-findings",),
                 dict(chore, first=files, files=None)),
                ("the ticket of a chore", (), dict(chore, first=ticket)),
                ("the settings, in the loop", ("--loop",), dict(no_git, files=["billing/rates.py"])),
                ("the settings for a chore", (), dict(chore, **no_git))):
            with self.subTest(name):
                refused(*flags, **over)
        self.fresh_repos()
        self.main_commit({SETTINGS: '{"env": {"HARNESS_MANUAL_PATHS": "billing/**"'}, "A half-written settings file")
        with self.subTest("settings on main that are not JSON"):
            refused("--loop", files=["billing/rates.py"])

    # ------------------------------------------------------------------ ready marks it for the owner (#843)
    def ready(self, pr, files, tickets):
        """`harness-pr ready P` of a PR with a clean harness review of its head, which changes `files` and closes
        `tickets`."""
        head = self.branch_head()
        view = {"url": f"https://github.com/o/r/pull/{pr}", "title": "Add the widget", "labels": [], "state": "OPEN",
                "headRefOid": head, "headRefName": BRANCH,
                "closingIssuesReferences": [{"number": n} for n in tickets]}
        self.scenario([{"match": ["pr", "ready", str(pr)], "stdout": ""},
                       {"match": ["pr", "edit", str(pr)], "stdout": ""},
                       {"match": ["pr", "view", str(pr), "--json"], "stdout_json": view}, REPO_VIEW,
                       *self.world({n: ["task"] for n in tickets}), fakegh.issue_entry(pr, pull_request=True, labels=[]),
                       *files_calls(pr, files),
                       *land_gate_calls(commits=self.pr_commits(head), pull=f"repos/o/r/pulls/{pr}", head=head)])
        return self.ok("ready", str(pr), cwd=self.main)

    def labelled(self):
        """The issues and pull requests that were given the `manual-land` label, by `gh issue|pr edit` or REST."""
        return {int(a[2]) for a in self.gh_argv() if a[:2] in (["issue", "edit"], ["pr", "edit"])
                and "--add-label" in a and "manual-land" in a[a.index("--add-label") + 1].split(",")}

    def test_ready_labels_an_owner_path(self):
        """The sweep and the watchdog read only the ticket's label to leave a ticket to the owner, so ready puts it on
        the PR and on every ticket it closes, and prints the line of a `manual-land` PR; any other PR gets neither."""
        for name, pr, files, tickets, waits in (
                ("two tickets", 34, ["widget.py", "scripts/verify.sh"], (12, 13), True),
                ("a moved file", 57, [changed_file("tools/verify.sh", 0, 0, was="scripts/verify.sh")], (12,), True),
                ("a path of the project, no ticket", 57, ["billing/rates.py"], (), True),
                ("no owner path", 34, ["pyproject.toml", "hooks/stop.py"], (12,), False)):
            with self.subTest(name):
                p = self.ready(pr, files, tickets)
                self.assertIn(["pr", "ready", str(pr)], self.gh_argv())
                self.assertEqual(self.labelled(), {pr, *tickets} if waits else set())
                self.assertEqual(p.stdout.splitlines()[1:],
                                 [f"manual-land: waiting for /harness:land {pr}"] if waits else [])


if __name__ == "__main__":
    unittest.main()
