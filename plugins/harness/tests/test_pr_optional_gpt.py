"""Optional GPT policy and pinned Claude rounds through harness-pr (#541)."""
from __future__ import annotations

import json
from pathlib import Path

from gitrepo_support import run_in_process
from pr_findings_support import BINS, TOOL, PostTest, executable, setUpModule, tearDownModule  # noqa: F401


class OptionalGPT(PostTest):
    mode = None
    invoked = False

    def env(self):
        env = super().env()
        if self.mode is None:
            env.pop("HARNESS_GPT")
        else:
            env["HARNESS_GPT"] = self.mode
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
        self.triaged({"candidates": [], "prior": []})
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
