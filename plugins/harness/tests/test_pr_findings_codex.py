"""Codex primary reviews through the findings and ready commands (#566)."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
from pathlib import Path

from gitrepo_support import run_in_process
import pr_findings_support as support
from pr_findings_support import BINS, MARKER, OWNER, REPO_VIEW, TOOL, PostTest, counts_line, executable, tearDownModule
from pr_support import at, files_calls, gate_calls, harness_review, pr_commit

MODEL = "gpt-6-astra"
BLOCKER = {"path": "src/app.py", "line": 3, "severity": "high", "body": "The input is counted twice."}
DISMISSIBLE = {"path": "tests/test_app.py", "line": 1, "severity": "medium", "body": "The fixture has no cap."}
LOW = {"path": "src/app.py", "line": 25, "severity": "low", "body": "The name still describes the old value."}


def setUpModule():
    support.setUpModule()
    executable(Path(BINS["fakebin"], "terminal-notifier"), "#!/bin/sh\nexit 0\n")
    executable(Path(BINS["fakebin"], "harness-gpt"), '#!/bin/sh\necho called >> "$GPT_CALLS"\nexit 1\n')


class CodexFindings(PostTest):
    invoked = False

    def env(self):
        return dict(super().env(), HARNESS_DRIVER="codex", GPT_CALLS=str(Path(self.tmp, "gpt.calls")))

    def call(self, *args):
        if self.invoked:
            return run_in_process(TOOL, args=args, cwd=self.main, env=self.env())
        self.invoked = True
        return self.pr(*args)

    def role(self, content, **changes):
        """A role start record, finalized by the supervisor unless the case specifies a running role."""
        self.n += 1
        ticket, role = changes.get("ticket", 12), changes.get("role", "reviewer")
        rid = f"20261130T090000Z-{ticket}-{role}-{self.n:016x}"
        state = Path(self.home, ".claude", "harness")
        folder = state / "runs" / rid
        folder.mkdir(parents=True)
        (folder / "events.jsonl").touch()
        (folder / "alive").touch()
        output = folder / "output.txt"
        if content is not None:
            text = json.dumps(content) + "\n\nVERDICT: reviewed.\n" if isinstance(content, list) else content
            output.write_text(text, encoding="utf-8")
        record = dict(id=rid, ticket=ticket, role=role, stage="review", driver="codex", model=MODEL,
                      effort="high", sandbox="read-only", head=self.head(), cwd=self.wt, log=str(folder / "events.jsonl"),
                      output=str(output), brief_sha256=hashlib.sha256(b"Review this head.").hexdigest(),
                      started_at="2026-11-30T09:00:00Z", ended_at="2026-11-30T09:01:00Z", pid=81234,
                      exit=0, outcome="ok", error=None)
        record.update(changes)
        path = state / "repos" / self.key() / "roles" / (rid + ".json")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(record), encoding="utf-8")
        return rid

    def findings_call(self, *flags):
        return self.call("findings", "12", "--worktree", self.wt, "--head", self.head(), "--json", *flags)

    def record(self, rid, *flags):
        done = self.findings_call("--review-run", rid, *flags)
        self.assertEqual(done.returncode, 0, done.stderr + done.stdout)
        return json.loads(done.stdout)

    def assertNothingPublished(self):
        self.assertEqual(self.posts(), [])
        self.assertEqual(self.comment_reviews(), [])
        self.assertFalse(Path(self.reviews_dir(), "rounds.json").exists())
        self.assertFalse(list(Path(self.reviews_dir()).glob("round-*")))
        self.assertFalse(Path(self.tmp, "gpt.calls").exists())

    def test_review_run_records_primary_provenance(self):
        self.open_pr(34, review_id=101)
        rid = self.role("Findings:\n" + json.dumps([BLOCKER]) + "\n\nVERDICT: needs changes.\n", effort="medium")
        receipt = Path(self.reviews_dir(), f"gpt-34-{self.head()}.json")
        receipt.parent.mkdir(parents=True, exist_ok=True)
        receipt.write_text('{"posted": false, "unresolved": []}', encoding="utf-8")
        ruling = Path(self.tmp, "ruling.txt")
        ruling.write_text("Ruling: preserve both inputs.\n", encoding="utf-8")
        result = self.record(rid, "--rulings", str(ruling))
        rnd, = self.load_rounds()
        # #657: the record holds no observed model, so the actual one is unknown and the request is kept apart;
        # a legacy run is never cross-family evidence.
        primary = rnd["primary"]
        keys = ("model", "requested_model", "effort", "provider", "family", "driver", "run")
        self.assertEqual({k: primary.get(k) for k in keys},
                         {"model": None, "requested_model": MODEL, "effort": "medium", "provider": "openai",
                          "family": "codex", "driver": "codex", "run": rid})
        self.assertFalse(primary.get("independent"))
        self.assertNotIn("reviewers", rnd)
        self.assertEqual((rnd["blocking"], rnd["head"], rnd["review_id"]), ([BLOCKER], self.head(), 101))
        self.assertEqual(result["round"], 1)
        post, = self.posts()
        payload = json.loads(post["stdin"])
        self.assertEqual(payload["event"], "COMMENT")
        self.assertEqual(payload["commit_id"], self.head())
        self.assertEqual(payload["body"].splitlines()[0], counts_line(MODEL + " via Codex", [BLOCKER]))
        self.assertIn(MARKER, payload["body"])
        self.assertIn(BLOCKER["body"], payload["comments"][0]["body"])
        notes = self.notes()
        for phrase in ("fresh process", "different model", "same provider"):
            self.assertIn(phrase, notes.lower())
        self.assertIn("Sol check: not run (Codex driver)", notes)
        self.assertIn("preserve both inputs", notes)
        self.assertFalse(list(Path(self.reviews_dir()).glob("gpt-*.json")))
        self.assertFalse(Path(self.tmp, "gpt.calls").exists())

    def test_unusable_review_run_refused(self):
        self.open_pr(34)
        for name, content, changes in [
            ("failed", [], {"outcome": "failed", "exit": 1, "error": "codex exited 1"}),
            ("usage limit", [], {"outcome": "usage-limit", "exit": 1, "error": "usage limit"}),
            ("stopped", [], {"outcome": "stopped", "exit": None, "error": "role stopped"}),
            ("still running, partial output", [], {"outcome": None, "ended_at": None, "exit": None}),
            ("different role", [], {"role": "planner"}),
            ("finished Sol reviewer", [], {"model": "gpt-6.2-sol"}),
            ("different ticket", [], {"ticket": 18}),
            ("different head", [], {"head": self.merge_base}),
            ("different driver", [], {"driver": "claude"}),
            ("record for another run", [], {"id": "another-reviewer-run"}),
            ("success with a nonzero exit", [], {"exit": 1}),
            ("missing output", None, {}),
            ("empty output", "", {}),
            ("only whitespace", "  \n", {}),
            ("verdict only", "VERDICT: no findings.\n", {}),
            ("array mentioned in error message", "Review failed before it could return [].\n", {}),
            ("invalid JSON", '[{"path":\nVERDICT: done.\n', {}),
            ("verdict object", '{"verdict":"pass"}', {}),
            ("singleton finding without array", json.dumps(BLOCKER), {}),
            ("invalid array member", ["not a finding"], {}),
            ("high finding missing its path", [{"severity": "high", "body": "Drops an input."}], {}),
            ("unknown severity", [dict(BLOCKER, severity="mdeium")], {}),
            ("unknown run", None, None),
        ]:
            with self.subTest(name=name):
                rid = "missing-reviewer" if changes is None else self.role(content, **changes)
                done = self.findings_call("--review-run", rid)
                self.assertEqual(done.returncode, 1, done.stderr + done.stdout)
                self.assertTrue(done.stderr.strip())
                self.assertNotIn("unrecognized arguments", done.stderr)
                self.assertNotIn("Traceback", done.stderr)
                self.assertNothingPublished()

    def test_gpt_flags_refused_under_codex(self):
        self.open_pr(34)
        for flags in (("--gpt-check",), ("--gpt-triage", self.review_file("{}"))):
            with self.subTest(flag=flags[0]):
                done = self.findings_call(*flags)
                self.assertNotEqual(done.returncode, 0, done.stdout)
                self.assertEqual(len(done.stderr.strip().splitlines()), 1, done.stderr)
                self.assertIn("codex", done.stderr.lower())
                self.assertIn("sol", done.stderr.lower())
                self.assertNothingPublished()

    def test_rereview_carries_prior_blockers_and_dismissals(self):
        self.open_pr(34, review_id=101)
        fixed = dict(LOW, severity="medium")
        rid1 = self.role([BLOCKER, DISMISSIBLE, fixed])
        first = self.record(rid1)
        when = dt.datetime.fromisoformat(self.load_rounds()[0]["at"].replace("Z", "+00:00")) + dt.timedelta(seconds=1)
        why = "The fixture is bounded by the caller."
        owner = {"author": {"login": OWNER}, "body": "dismiss tests/test_app.py:1 " + why,
                 "createdAt": when.isoformat(), "url": "https://github.com/o/r/issues/12#issuecomment-77"}
        head = self.commit("tests/test_app.py", "# An extra test.\n" + Path(self.wt, "tests/test_app.py").read_text())
        self.open_pr(34, head=head, review_id=102, comments=[owner])
        shifted = dict(DISMISSIBLE, line=2)
        rid2 = self.role([BLOCKER, shifted])
        result = self.record(rid2)
        prior, current = self.load_rounds()
        self.assertEqual((prior["primary"]["run"], current["primary"]["run"]), (rid1, rid2))
        self.assertNotIn("reviewers", current)
        self.assertEqual((current["round"], current["base"], current["head"]), (2, first["head"], head))
        self.assertEqual(result["record"], {"stage": "fix", "result": "fail"})
        self.assertEqual(current["blocking"], [BLOCKER])
        self.assertEqual(current["dismissed"], [dict(shifted, **{"from": "blocking", "why": why, "url": owner["url"]})])
        self.assertEqual(len(self.posts()), 2)
        payload = json.loads(self.posts()[1]["stdin"])
        self.assertEqual((payload["commit_id"], payload["body"].splitlines()[0]),
                         (head, counts_line(MODEL + " via Codex", [BLOCKER])))
        self.assertIn(BLOCKER["body"], payload["comments"][0]["body"])
        self.assertNotIn(DISMISSIBLE["body"], json.dumps(payload))

    def test_ready_accepts_astra_reviewed_head(self):
        self.open_pr(34)
        self.record(self.role("Findings:\n```json\n[]\n```\n\nVERDICT: approved.\n"))
        post, = self.posts()
        payload = json.loads(post["stdin"])
        self.assertEqual(payload["body"].splitlines()[0], counts_line(MODEL + " via Codex", []))
        self.assertIn(MARKER, payload["body"])
        self.assertEqual(payload["commit_id"], self.head())
        review, comments = harness_review(101, at(10))
        review.update(body=payload["body"], commit_id=payload["commit_id"])
        commit = dict(pr_commit("a", at(9)), sha=self.head())
        view = {"match": ["pr", "view", "34", "--json"], "stdout_json": {
            "url": "https://github.com/o/r/pull/34", "title": "Update the app", "labels": [],
            "closingIssuesReferences": [{"number": 12}]}}
        self.scenario([REPO_VIEW, view, {"match": ["pr", "ready", "34"], "stdout": ""}]
                      + gate_calls([(review, comments)], [commit]) + files_calls(34, ["src/app.py"]))
        done = self.call("ready", "34")
        self.assertEqual(done.returncode, 0, done.stderr + done.stdout)
        self.assertTrue(any(c["argv"] == ["pr", "ready", "34"] for c in self.gh_calls()))

    def test_flag_conflicts(self):
        self.open_pr(34)
        rid = self.role([])
        file = self.review_file([])
        for flags in (("--review", file), ("--model", MODEL), ("--gpt-check",), ("--gpt-triage", file)):
            with self.subTest(flag=flags[0]):
                done = self.findings_call("--review-run", rid, *flags)
                self.assertNotEqual(done.returncode, 0)
                self.assertIn("--review-run", done.stderr)
                self.assertIn(flags[0], done.stderr.replace("--review-run", ""))
                self.assertNothingPublished()
