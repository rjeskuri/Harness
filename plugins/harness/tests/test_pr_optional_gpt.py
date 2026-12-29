"""Optional GPT policy and pinned Claude rounds through harness-pr (#541)."""
from __future__ import annotations

import json
import shutil
from pathlib import Path

from gitrepo_support import run_in_process
from pr_findings_support import BINS, TOOL, PostTest, executable, setUpModule, tearDownModule  # noqa: F401

SOL = "gpt-6.2-sol"
BLOCKER = {"path": "src/app.py", "line": 3, "body": "Returns stale data.", "severity": "high"}
SWITCH = r"HARNESS_SOL_CHECK|sol-check-off"          # either form's name shows that the switch is the reason
NOBODY = r"(?i)no reviewer ran"


class OptionalGPT(PostTest):
    mode = None
    invoked = False
    sol_check = None                    # HARNESS_SOL_CHECK; the switch's file form sits under the scratch HOME

    def env(self):
        env = super().env()
        if self.mode is None:
            env.pop("HARNESS_GPT")
        else:
            env["HARNESS_GPT"] = self.mode
        if self.sol_check is not None:
            env["HARNESS_SOL_CHECK"] = self.sol_check
        return env

    def call(self, *args):
        if self.invoked:
            return run_in_process(TOOL, args=args, cwd=self.wt, env=self.env())
        self.invoked = True
        return self.pr(*args, cwd=self.wt)

    def result(self, *args):
        done = self.call(*args, "--json")
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def fake(self, name, body):
        path = Path(BINS["fakebin"]) / name
        executable(path, "#!/bin/sh\n" + body + "\n")
        self.addCleanup(path.unlink, missing_ok=True)

    def test_committed_settings_win_and_missing_codex_is_reported(self):
        default = self.result("gpt-status")
        self.assertEqual(default["mode"], "auto")
        self.assertFalse(default["available"])
        self.assertIn("PATH", default["reason"])
        machine = Path(self.home) / ".claude/settings.json"
        machine.parent.mkdir(exist_ok=True)
        machine.write_text(json.dumps({"env": {"HARNESS_GPT": "off"}}))
        self.assertEqual(self.result("gpt-status")["mode"], "off")
        self.mode = "on"
        self.assertEqual(self.result("gpt-status")["mode"], "on")
        new_project = str(Path(self.tmp) / "future-project")
        self.assertEqual(self.result("gpt-status", "--worktree", new_project)["mode"], "on")
        self.commit(".claude/settings.json", '{"env":{"HARNESS_GPT":"off"}}', self.main)
        self.commit(".claude/settings.json", '{"env":{"HARNESS_GPT":"on"}}')
        (Path(self.wt) / ".claude/settings.json").write_text('{"env":{"HARNESS_GPT":"auto"}}')
        self.assertEqual(self.result("gpt-status")["mode"], "off")

    def test_off_records_claude_on_first_and_fixed_head(self):
        self.mode = "off"
        self.fake("codex", 'test "$1 $2" = "login status"')
        attempted = Path(self.tmp) / "gpt-attempted"
        self.fake("harness-gpt", f'touch "{attempted}"\necho "unexpected GPT review" >&2\nexit 1')
        self.open_pr(34)
        first_head = self.head()
        args = ["findings", "12", "--model", "opus", "--review", self.review_file([])]
        first = self.result(*args, "--head", first_head, "--gpt-check")
        self.assertEqual(first["record"], {"stage": "review", "result": "pass"})
        self.assertNotIn("candidates_file", first)
        self.assertEqual(list(Path(self.reviews_dir()).glob("*-candidates.json")), [])
        self.assertIn("GPT review: off (HARNESS_GPT=off)", Path(first["files"]["notes"]).read_text())
        latest = self.result("findings", "12", "--latest")
        self.assertEqual((latest["head"], latest["mode"], latest["reviewers"]), (first_head, "claude", ["opus"]))
        head = self.commit("src/app.py", "fixed = True\n")
        self.open_pr(34)
        fix = self.result(*args, "--head", head)
        self.assertEqual(fix["record"], {"stage": "fix", "result": "pass"})
        latest = self.result("findings", "12", "--latest")
        self.assertEqual(latest["head"], head)
        self.assertEqual(latest["reviewers"], ["opus"])
        self.assertFalse(attempted.exists(), "harness-gpt ran with HARNESS_GPT=off")

    def test_auto_retries_only_availability_and_strict_stops_after_one_attempt(self):
        self.fake("codex", 'test "$1 $2" = "login status"')
        self.open_pr(34)
        log = Path(self.tmp) / "attempts"
        code = Path(self.tmp) / "exit"
        self.fake("harness-gpt", f'echo attempted >> "{log}"\nexit "$(cat "{code}")"')
        args = ["findings", "12", "--head", self.head(), "--gpt-check", "--review", self.review_file([])]
        self.mode = "on"
        code.write_text("75")
        self.assertNotEqual(self.call(*args).returncode, 0)
        self.assertEqual(len(log.read_text().splitlines()), 1)
        self.mode = "auto"
        code.write_text("1")
        self.assertNotEqual(self.call(*args).returncode, 0)
        self.assertEqual(len(log.read_text().splitlines()), 2)
        self.assertFalse(self.posts())
        code.write_text("75")
        result = self.result(*args)
        self.assertEqual(len(log.read_text().splitlines()), 4)
        self.assertIn("Codex unavailable after one retry", Path(result["files"]["notes"]).read_text())
        self.assertEqual(self.result("findings", "12", "--latest")["reviewers"], ["opus"])

    def test_fix_outage_waits_for_claude_and_keeps_its_unresolved_blocker(self):
        self.mode = "auto"
        self.fake("codex", 'test "$1 $2" = "login status"')
        self.open_pr(34)
        head = self.head()
        self.fake("harness-gpt", "echo '" + json.dumps({"head": head, "model": "gpt-6.2-sol",
                                                       "findings": [], "prior_fixed": []}) + "'")
        blocker = [{"path": "src/app.py", "line": 3, "body": "Returns stale data.", "severity": "high"}]
        args = ["findings", "12", "--head"]
        review = ["--review", self.review_file(blocker), "--model", "opus"]
        self.result(*args, head, "--gpt-check", *review)
        fix = self.commit("src/app.py", "changed = True\n")
        self.open_pr(34)
        executable(Path(BINS["fakebin"]) / "harness-gpt", "#!/bin/sh\nexit 75\n")
        before = len(self.posts())
        fallback = self.result(*args, fix, "--gpt-check")
        self.assertEqual(fallback["result"], "claude-review")
        self.assertEqual(len(self.posts()), before)
        self.assertEqual(self.result("findings", "12", "--latest")["head"], head)
        recorded = self.result(*args, fix, *review)
        self.assertEqual(recorded["record"], {"stage": "fix", "result": "fail"})
        self.assertEqual(recorded["blocking"][0]["body"], blocker[0]["body"])
        self.assertIn("Codex unavailable after one retry", Path(recorded["files"]["notes"]).read_text())

    # ------------------------------------------------------ the owner's switch for the check (#839)
    # Switched off, the tests leave the real harness-gpt in place: it answers for a check that never ran, which a
    # fake could hide. A check that does run is a fake one, for no test may reach Codex.
    def check_answers(self, head):
        self.fake("harness-gpt", "echo '" + json.dumps({"head": head, "model": SOL, "findings": [],
                                                       "prior_fixed": []}) + "'")

    def latest(self):
        return self.result("findings", "12", "--latest")

    def last_body(self):
        return json.loads(self.posts()[-1]["stdin"])["body"]

    def switched_off_after_a_checked_round(self, findings):
        """A first round that both reviewers made, a fix commit, then the switch. Returns both heads."""
        self.sol_check = None
        shutil.rmtree(self.reviews_dir(), ignore_errors=True)
        head = self.head()
        self.open_pr(34)
        self.check_answers(head)
        self.result("findings", "12", "--head", head, "--gpt-check", "--review", self.review_file(findings),
                    "--model", "opus")
        self.assertEqual(self.latest()["reviewers"], ["opus", SOL])
        (Path(BINS["fakebin"]) / "harness-gpt").unlink()
        fix = self.commit("src/app.py", f"fixed = '{head}'\n")
        self.open_pr(34)
        self.sol_check = "off"
        return head, fix

    def test_switched_off_check_is_not_a_reviewer(self):
        self.fake("codex", 'test "$1 $2" = "login status"')
        self.open_pr(34)
        head = self.head()
        switch_file = Path(self.home) / ".claude/harness/sol-check-off"
        for label, mode, value in (("environment", "auto", "off"), ("environment, strict GPT", "on", " OFF "),
                                   ("file", "auto", None)):
            with self.subTest(label):
                shutil.rmtree(self.reviews_dir(), ignore_errors=True)
                self.mode, self.sol_check = mode, value
                if value is None:
                    switch_file.parent.mkdir(parents=True, exist_ok=True)
                    switch_file.touch()
                before = len(self.posts())
                first = self.result("findings", "12", "--head", head, "--gpt-check", "--review",
                                    self.review_file([BLOCKER]), "--model", "opus")
                latest = self.latest()
                self.assertEqual((latest["head"], latest["reviewers"]), (head, ["opus"]))
                self.assertEqual([f["body"] for f in first["blocking"]], [BLOCKER["body"]])
                self.assertNotIn(SOL, json.dumps(first))
                self.assertEqual(len(self.posts()), before + 1)
                self.assertIn("opus", self.last_body())
                self.assertNotIn(SOL, self.last_body())
                notes = Path(first["files"]["notes"]).read_text()
                self.assertRegex(notes, SWITCH)
                self.assertNotRegex(notes, NOBODY)               # Claude did

    def test_switched_off_fix_round_asks_for_claude(self):
        self.fake("codex", 'test "$1 $2" = "login status"')
        for label, mode, findings in (("an open finding", "auto", [BLOCKER]), ("nothing open", "auto", []),
                                      ("strict GPT", "on", [BLOCKER])):
            with self.subTest(label):
                self.mode = mode
                head, fix = self.switched_off_after_a_checked_round(findings)
                rounds, before = self.load_rounds(), len(self.posts())
                answer = self.result("findings", "12", "--head", fix, "--gpt-check")
                self.assertEqual((answer.get("result"), answer["head"]), ("claude-review", fix))
                self.assertRegex(json.dumps(answer), SWITCH)
                self.assertRegex(json.dumps(answer), NOBODY)
                self.assertEqual(len(self.posts()), before)
                self.assertEqual(self.load_rounds(), rounds)
                latest = self.latest()
                self.assertEqual(latest["head"], head)
                self.assertEqual([f["body"] for f in latest["blocking"]], [f["body"] for f in findings])

    def test_claude_review_after_the_switch_is_recorded(self):
        self.fake("codex", 'test "$1 $2" = "login status"')
        for mode, findings, result in (("auto", [BLOCKER], "fail"), ("on", [], "pass")):
            with self.subTest(mode=mode, result=result):
                self.mode = mode
                _, fix = self.switched_off_after_a_checked_round([BLOCKER])
                rounds = self.load_rounds()
                self.result("findings", "12", "--head", fix, "--gpt-check")
                recorded = self.result("findings", "12", "--head", fix, "--review", self.review_file(findings),
                                       "--model", "opus")
                self.assertEqual(recorded["record"], {"stage": "fix", "result": result})
                latest = self.latest()
                self.assertEqual((latest["head"], latest.get("reviewers")), (fix, ["opus"]))
                self.assertEqual([f["body"] for f in latest["blocking"]], [f["body"] for f in findings])
                self.assertIn("opus", self.last_body())
                self.assertNotIn(SOL, self.last_body())
                self.assertNotRegex(Path(recorded["files"]["notes"]).read_text(), NOBODY)
                self.assertEqual(self.load_rounds()[:-1], rounds)        # the paired round stays as it was recorded

    def test_a_check_that_ran_keeps_both_names(self):
        self.fake("codex", 'test "$1 $2" = "login status"')
        self.open_pr(34)
        head = self.head()
        self.check_answers(head)
        for value in (None, "on"):
            with self.subTest(HARNESS_SOL_CHECK=value):
                shutil.rmtree(self.reviews_dir(), ignore_errors=True)
                self.sol_check = value
                self.result("findings", "12", "--head", head, "--gpt-check", "--review", self.review_file([]),
                            "--model", "opus")
                latest = self.latest()
                self.assertEqual((latest["head"], latest["reviewers"]), (head, ["opus", SOL]))
                self.assertIn(f"opus + {SOL}", self.last_body())
