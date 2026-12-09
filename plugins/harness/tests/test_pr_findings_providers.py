"""Primary review evidence across provider families (#657, epic #647).

    python3 -m unittest discover -s plugins/harness/tests -p test_pr_findings_providers.py -v

`harness-pr findings N --worktree W --head H --review-run ID --json` publishes a completed reviewer run as the primary
review. Beside the Codex checkout run of #566 (test_pr_findings_codex, kept as the legacy flow), it takes a bundle
reviewer run of any supported driver (claude, codex, gemini): the launcher's record at repos/<key>/roles/<ID>.json
(#654, #655) with role reviewer, the ticket, `stage`, `head`, `base`, outcome ok and exit 0, the bundle binding
`brief_sha256`, `evidence_sha256`, `manifest_sha256` and `receipt_sha256` (the sha256 of the compact JSON
{"head", "brief_sha256", "evidence_sha256", "manifest_sha256"}, in that order, as snapshot.discover persists the
receipt), and `output_sha256`, the sha256 of runs/<ID>/output.txt's bytes when the run completed. runs/<ID>/manifest.json
keeps the exact bytes of the bundle's manifest, whose `files` rows name the paths the reviewer saw.

Pinned here:
- A bundle run is published only when its head is --head, its base the round's review base (the merge-base on a first
  round, the previous reviewed head on a re-review), its receipt recomputes from its own binding, its manifest copy
  hashes to manifest_sha256, its output lies in runs/<ID>/ and hashes to output_sha256, and the manifest's files hold
  every path changed between base and head (an empty array authorizes nothing without that coverage). Otherwise:
  exit 1, nothing posted, no round, no Sol call.
- The round's `primary`: run, driver, family (claude, codex or gemini), provider (the vendor: anthropic, openai,
  google), model (the record's own nonblank observed_model, else null: a requested model is never the actual one),
  requested_model (the record's model), output_sha256, receipt_sha256, and independent (true only as below).
- notes.md names the run and the requested model, the observed one when known, and says unknown when it is not.
- With HARNESS_REVIEW_DRIVER set (#652: any value requires an independent review) the reviewer's family must be known
  and differ from the executed builder family: the providers on the ticket cache's writing-stage attempts (tests,
  code, fix, ci; #653 records each attempt's provider). Attempts that name none (entries from before #653) leave the
  builder unknown, which is never independent; a legacy run (no output_sha256) is never certified; a Sol check is
  advisory and never certifies a round. Refused before publication.
- Owner dismissals carry across a provider change, and a retry after an interrupted publication posts nothing new.

Left open: the posted review's label beyond the counts (it names an observed model when there is one), the wording
of notes.md and of the refusals, the --json fields beyond the round's.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

sys.dont_write_bytecode = True

import pr_findings_support as support  # noqa: E402
from gitrepo_support import run_in_process  # noqa: E402
from pr_findings_support import (BINS, GIT, MARKER, OWNER, TOOL, PostTest, executable, opus_verdicts,  # noqa: E402
                                 tearDownModule, write)  # noqa: F401  (tearDownModule: unittest's)

BLOCKER = {"path": "src/app.py", "line": 3, "severity": "high", "body": "The input is counted twice."}
DISMISSIBLE = {"path": "tests/test_app.py", "line": 1, "severity": "medium", "body": "The fixture has no cap."}
CHANGED = ("src/app.py", "tests/test_app.py")           # what the branch changes since the merge-base
CLEAN = "Findings:\n```json\n[]\n```\n\nVERDICT: approved.\n"
VENDOR = {"claude": "anthropic", "codex": "openai", "gemini": "google"}
REQUESTED = {"claude": "opus", "codex": "gpt-6-astra", "gemini": "gemini-3-pro"}
# (driver, requested model, observed_model as the record holds it, the actual model the round records)
IDENTITIES = [("claude", "opus", "claude-opus-5-5", "claude-opus-5-5"),
              ("codex", "gpt-6-astra", None, None),
              ("gemini", "gemini-3-pro", "", None)]

GPT = r'''import json, os, sys
argv = sys.argv[1:]
sys.stdin.read()
with open(os.environ["GPT_CALLS"], "a", encoding="utf-8") as fh:
    fh.write(" ".join(argv) + "\n")
print(json.dumps({"head": argv[argv.index("--head") + 1], "model": "gpt-6.2-sol", "findings": [], "prior_fixed": []}))
'''


def setUpModule():
    support.setUpModule()
    executable(os.path.join(BINS["fakebin"], "harness-gpt"), f"#!{sys.executable}\n" + GPT)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def compact(value):
    """JSON bytes as snapshot.json_bytes writes a receipt: no spaces, keys in insertion order."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def review_text(content):
    return json.dumps(content) + "\n\nVERDICT: reviewed.\n" if isinstance(content, list) else content


def attempt(stage, provider=None):
    """A passing ticket-cache attempt as harness-work records it since #653 (provider; driver on a Codex one); with no
    provider, an entry from before #653."""
    entry = {"stage": stage, "tier": "gpt-6.2-sol" if provider == "codex" else "opus", "effort": "high",
             "result": "pass", "at": "2026-12-07T08:00:00Z"}
    if provider == "codex":
        entry["driver"] = "codex"
    if provider:
        entry.update(provider=provider, observed_model=None)
    return entry


class ProviderFindings(PostTest):
    invoked = False
    review_driver = None        # HARNESS_REVIEW_DRIVER for the calls, when a test sets one

    def env(self):
        env = dict(super().env(), GPT_CALLS=str(Path(self.tmp, "gpt.calls")))
        if self.review_driver:
            env["HARNESS_REVIEW_DRIVER"] = self.review_driver
        return env

    def call(self, *args):
        if self.invoked:
            return run_in_process(TOOL, args=args, cwd=self.main, env=self.env())
        self.invoked = True
        return self.pr(*args)

    def state(self, *parts):
        return Path(self.home, ".claude", "harness", *parts)

    def run_dir(self, rid):
        return self.state("runs", rid)

    def record_path(self, rid):
        return self.state("repos", self.key(), "roles", rid + ".json")

    def read_record(self, rid):
        return json.loads(self.record_path(rid).read_text(encoding="utf-8"))

    def save_record(self, rid, record):
        path = self.record_path(rid)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(record), encoding="utf-8")

    def blob(self, head, path):
        p = subprocess.run([GIT, "-C", self.wt, "show", f"{head}:{path}"], env=self.env(), capture_output=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        return p.stdout

    def new_run(self, ticket, content):
        self.n += 1
        rid = f"20261207T090000Z-{ticket}-reviewer-{self.n:016x}"
        folder = self.run_dir(rid)
        folder.mkdir(parents=True)
        (folder / "events.jsonl").touch()
        (folder / "alive").touch()
        if content is not None:
            (folder / "output.txt").write_bytes(review_text(content).encode("utf-8"))
        return rid, folder

    def bundle_run(self, content, driver="claude", *, requested=None, observed=None, ticket=12, head=None, base=None,
                   stage="review", paths=CHANGED, **changes):
        """A completed bundle reviewer run of `driver`, bound as the launcher binds it: the record, output.txt (none
        for content None) and the manifest copy listing `paths` as they are at `head`. `changes` replace record
        fields afterwards."""
        head = head or self.head()
        base = base or self.merge_base
        rid, folder = self.new_run(ticket, content)
        files = []
        for path in paths:
            data = self.blob(head, path)
            files.append({"path": path, "oid": self.git(self.wt, "rev-parse", f"{head}:{path}"), "size": len(data),
                          "sha256": sha(data)})
        manifest = compact({"head": head, "created_at": "2026-12-07T08:59:00+00:00",
                            "expires_at": "2026-12-07T09:59:00+00:00", "bounds": {}, "files": files, "missing": [],
                            "excluded": {}, "relationships": [], "evidence": []})
        (folder / "manifest.json").write_bytes(manifest)
        brief = compact({"ticket": ticket, "review": {"head": head, "base": base,
                                                      "mode": "fix" if stage == "fix" else "full"}})
        binding = {"head": head, "brief_sha256": sha(brief), "evidence_sha256": sha(b"[]"),
                   "manifest_sha256": sha(manifest)}
        record = dict(id=rid, ticket=ticket, role="reviewer", stage=stage, driver=driver, base=base,
                      model=requested or REQUESTED[driver], effort="high", observed_model=observed,
                      sandbox="read-only", cwd=str(Path(self.tmp, "bundles", f"role-{self.n}", "session")),
                      private_identity=[16777230, 4000 + self.n, 1765097940.0], log=str(folder / "events.jsonl"),
                      output=str(folder / "output.txt"), run_timeout=480, started_at="2026-12-07T09:00:00Z",
                      ended_at="2026-12-07T09:04:00Z", pid=81234, exit=0, outcome="ok", error=None, **binding,
                      receipt_sha256=sha(compact(binding)))
        if content is not None:
            record["output_sha256"] = sha((folder / "output.txt").read_bytes())
        if driver == "claude":
            record.update(observed_effort="high", observed_session_id="5f0c1d2e-7a41-4c3b-9d8e-0123456789ab")
        record.update(changes)
        self.save_record(rid, record)
        return rid

    def checkout_run(self, content):
        """A Codex checkout reviewer run as #566 records it: no base, bundle binding or output digest."""
        rid, folder = self.new_run(12, content)
        self.save_record(rid, dict(
            id=rid, ticket=12, role="reviewer", stage="review", driver="codex", model="gpt-6-astra", effort="high",
            sandbox="read-only", head=self.head(), cwd=self.wt, log=str(folder / "events.jsonl"),
            output=str(folder / "output.txt"), brief_sha256=sha(b"Review this head."),
            started_at="2026-12-07T09:00:00Z", ended_at="2026-12-07T09:01:00Z", pid=81234, exit=0, outcome="ok",
            error=None))
        return rid

    def attempts(self, *entries):
        path = self.state("repos", self.key(), "tickets", "12.json")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"number": 12, "attempts": list(entries)}), encoding="utf-8")

    def findings_call(self, *flags):
        return self.call("findings", "12", "--worktree", self.wt, "--head", self.head(), "--json", *flags)

    def publish(self, rid):
        done = self.findings_call("--review-run", rid)
        self.assertEqual(done.returncode, 0, done.stderr + done.stdout)
        return json.loads(done.stdout)

    def reset(self):
        shutil.rmtree(self.reviews_dir(), True)
        Path(self.gh_log).unlink(missing_ok=True)

    def assertNothingPublished(self):
        self.assertEqual(self.posts(), [])
        self.assertEqual(self.comment_reviews(), [])
        self.assertFalse(Path(self.reviews_dir(), "rounds.json").exists())
        self.assertFalse(list(Path(self.reviews_dir()).glob("round-*")))
        self.assertFalse(Path(self.tmp, "gpt.calls").exists())

    def assertRefused(self, done):
        self.assertEqual(done.returncode, 1, done.stderr + done.stdout)
        self.assertTrue(done.stderr.strip())
        self.assertNotIn("Traceback", done.stderr)
        self.assertNothingPublished()

    def assertCounts(self, payload, line):
        first = payload["body"].splitlines()[0]
        self.assertTrue(first.startswith("Harness review (") and first.endswith("): " + line), first)
        return first

    # ----------------------------------------------------------------------------------------------- the tests
    def test_primary_review_records_actual_provenance(self):
        self.open_pr(34, review_id=101)
        for driver, requested, observed, actual in IDENTITIES:
            with self.subTest(driver=driver):
                self.reset()
                rid = self.bundle_run("Findings:\n" + json.dumps([BLOCKER]) + "\n\nVERDICT: needs changes.\n", driver,
                                      requested=requested, observed=observed)
                output = (self.run_dir(rid) / "output.txt").read_bytes()
                receipt = self.read_record(rid)["receipt_sha256"]
                result = self.publish(rid)
                self.assertEqual((result["round"], result["blocking"]), (1, [BLOCKER]))
                rnd, = self.load_rounds()
                self.assertEqual((rnd["head"], rnd["base"], rnd["review_id"]), (self.head(), self.merge_base, 101))
                expected = {"run": rid, "driver": driver, "family": driver, "provider": VENDOR[driver],
                            "model": actual, "requested_model": requested, "output_sha256": sha(output),
                            "receipt_sha256": receipt}
                primary = rnd.get("primary") or {}
                self.assertEqual({k: primary.get(k) for k in expected}, expected)
                self.assertFalse(primary.get("independent"))     # no builder evidence: never proven independent
                post, = self.posts()
                payload = json.loads(post["stdin"])
                self.assertEqual(payload["commit_id"], self.head())
                self.assertIn(MARKER, payload["body"])
                self.assertIn(BLOCKER["body"], payload["comments"][0]["body"])
                first = self.assertCounts(payload, "1 finding, 1 high, 0 medium, 0 low.")
                if actual:
                    self.assertIn(actual, first)
                notes = self.notes()
                for text in (rid, requested) + ((actual,) if actual else ()):
                    self.assertIn(text, notes)
                if not actual:
                    self.assertIn("unknown", notes.lower())
                self.assertFalse(Path(self.tmp, "gpt.calls").exists())

    def test_empty_invalid_and_unavailable_are_distinct(self):
        self.open_pr(34)

        def lose_output(rid):
            (self.run_dir(rid) / "output.txt").unlink()

        for name, driver, content, fields, after in [
            ("complete run, no findings array", "codex", "VERDICT: no findings.\n", {}, None),
            ("empty array without the test file in the bundle", "claude", CLEAN, {"paths": ("src/app.py",)}, None),
            ("empty array from a nonzero exit", "gemini", CLEAN,
             {"outcome": "invalid", "exit": 1, "error": "adapter exited unsuccessfully"}, None),
            ("provider unavailable, no output", "claude", None,
             {"outcome": "unavailable", "exit": 1, "error": "Claude Code has no verified first-party subscription login"},
             None),
            ("success whose output is gone", "codex", CLEAN, {}, lose_output),
        ]:
            with self.subTest(name=name):
                rid = self.bundle_run(content, driver, **fields)
                if after:
                    after(rid)
                self.assertRefused(self.findings_call("--review-run", rid))
        rid = self.bundle_run(CLEAN, "claude")
        result = self.publish(rid)
        self.assertEqual((result["round"], result["blocking"], result["low"], result["outside"], result["record"]),
                         (1, [], [], [], {"stage": "review", "result": "pass"}))
        post, = self.posts()
        payload = json.loads(post["stdin"])
        self.assertEqual((payload["commit_id"], payload.get("comments") or []), (self.head(), []))
        self.assertIn(MARKER, payload["body"])
        rnd, = self.load_rounds()
        self.assertEqual(((rnd.get("primary") or {}).get("run"), rnd["blocking"]), (rid, []))

    def test_stale_or_substituted_review_evidence_is_refused(self):
        first = self.head()
        head = self.commit("tests/test_app.py", "# An extra test.\n" + Path(self.wt, "tests/test_app.py").read_text())
        self.open_pr(34)

        def alter_output(rid):
            (self.run_dir(rid) / "output.txt").write_text(CLEAN, encoding="utf-8")

        def manifest_with_more(rid):
            path = self.run_dir(rid) / "manifest.json"
            manifest = json.loads(path.read_bytes())
            data = self.blob(head, "lib/x.py")
            manifest["files"].append({"path": "lib/x.py", "oid": self.git(self.wt, "rev-parse", f"{head}:lib/x.py"),
                                      "size": len(data), "sha256": sha(data)})
            path.write_bytes(compact(manifest))
            return path

        def substitute_manifest(rid):
            path = manifest_with_more(rid)
            record = self.read_record(rid)
            record["manifest_sha256"] = sha(path.read_bytes())      # the receipt still binds the approved manifest
            self.save_record(rid, record)

        def other_output(rid):
            other = self.bundle_run([BLOCKER], "claude")
            record = self.read_record(rid)
            record.update(output=str(self.run_dir(other) / "output.txt"),
                          output_sha256=sha((self.run_dir(other) / "output.txt").read_bytes()))
            self.save_record(rid, record)

        def other_id(rid):
            record = self.read_record(rid)
            record["id"] = f"20261207T090000Z-12-reviewer-{0xfeed:016x}"
            self.save_record(rid, record)

        for name, fields, after in [
            ("the head moved after the review", {"head": first}, None),
            ("a base after the merge-base on a first review", {"base": first}, None),
            ("another ticket's run", {"ticket": 18}, None),
            ("output rewritten after the run", {}, alter_output),
            ("manifest copy changed after the run", {}, manifest_with_more),
            ("manifest and its digest substituted, receipt kept", {}, substitute_manifest),
            ("output of another run", {}, other_output),
            ("record holding another run's ID", {}, other_id),
        ]:
            with self.subTest(name=name):
                rid = self.bundle_run([BLOCKER], "claude", **fields)
                if after:
                    after(rid)
                self.assertRefused(self.findings_call("--review-run", rid))
        rid = self.bundle_run([BLOCKER], "codex")       # the same evidence, untouched, is published
        result = self.publish(rid)
        self.assertEqual((result["head"], result["blocking"]), (head, [BLOCKER]))
        self.assertEqual(len(self.posts()), 1)

    def test_dismissals_and_republication_survive_provider_change(self):
        self.open_pr(34, review_id=101)
        head1 = self.head()
        rid1 = self.bundle_run([BLOCKER, DISMISSIBLE], "codex")
        self.publish(rid1)
        round1, = self.load_rounds()
        when = dt.datetime.fromisoformat(round1["at"].replace("Z", "+00:00")) + dt.timedelta(seconds=1)
        why = "The fixture is bounded by the caller."
        owner = {"author": {"login": OWNER}, "body": "dismiss tests/test_app.py:1 " + why,
                 "createdAt": when.isoformat(), "url": "https://github.com/o/r/issues/12#issuecomment-77"}
        head2 = self.commit("tests/test_app.py", "# An extra test.\n" + Path(self.wt, "tests/test_app.py").read_text())
        self.open_pr(34, head=head2, review_id=102, comments=[owner])
        shifted = dict(DISMISSIBLE, line=2)
        rid2 = self.bundle_run([BLOCKER, shifted], "claude", stage="fix", base=head1)
        self.publish(rid2)
        self.assertEqual(len(self.posts()), 2)
        sent = [json.loads(p["stdin"]) for p in self.posts()]
        self.assertEqual(sent[1]["commit_id"], head2)
        self.assertIn(BLOCKER["body"], json.dumps(sent[1]))
        self.assertNotIn(DISMISSIBLE["body"], json.dumps(sent[1]))
        # The post reached GitHub but the round was never recorded: the same run is submitted again.
        rounds = json.loads(Path(self.reviews_dir(), "rounds.json").read_text(encoding="utf-8"))
        write(os.path.join(self.reviews_dir(), "rounds.json"), json.dumps(rounds[:1]))
        on_github = [{"id": 101, "user": {"login": OWNER}, "body": sent[0]["body"], "state": "COMMENTED",
                      "submitted_at": "2026-12-07T09:05:00Z", "commit_id": head1},
                     {"id": 102, "user": {"login": OWNER}, "body": sent[1]["body"], "state": "COMMENTED",
                      "submitted_at": "2026-12-07T09:35:00Z", "commit_id": head2}]
        self.open_pr(34, head=head2, review_id=103, comments=[owner], reviews=on_github)
        result = self.publish(rid2)
        self.assertEqual(len(self.posts()), 2)                  # nothing posted again
        prior, current = self.load_rounds()
        self.assertEqual(((prior.get("primary") or {}).get("family"), (current.get("primary") or {}).get("family")),
                         ("codex", "claude"))
        self.assertEqual((current["primary"]["run"], current["round"], current["base"], current["head"]),
                         (rid2, 2, head1, head2))
        self.assertEqual((current["review_id"], result["record"]), (102, {"stage": "fix", "result": "fail"}))
        self.assertEqual(current["blocking"], [BLOCKER])
        self.assertEqual(current["dismissed"], [dict(shifted, **{"from": "blocking", "why": why, "url": owner["url"]})])

    def test_explicit_independence_needs_a_known_other_builder_family(self):
        self.open_pr(34)
        claude_built = (attempt("tests", "claude"), attempt("code", "claude"))
        for name, setting, entries, run in [
            ("the executed builder is the reviewer's family", "auto",
             (attempt("tests", "codex"), attempt("code", "codex")), lambda: self.bundle_run([], "codex")),
            ("attempts from before #653 name no builder", "codex",
             (attempt("tests"), attempt("code")), lambda: self.bundle_run([], "codex")),
            ("a legacy run without an output digest", "codex", claude_built, lambda: self.checkout_run([])),
        ]:
            with self.subTest(name=name):
                self.review_driver = setting
                self.attempts(*entries)
                self.assertRefused(self.findings_call("--review-run", run()))
        with self.subTest(name="a Sol check stays advisory"):
            self.review_driver = "codex"
            self.attempts(*claude_built)
            check = self.findings_call("--review", self.review_file([]), "--gpt-check")
            self.assertNotIn("Traceback", check.stderr)
            if check.returncode == 0 and json.loads(check.stdout).get("result") == "triage":
                self.n += 1
                verdicts = write(os.path.join(self.tmp, "verdicts-in", f"verdicts-{self.n}.json"),
                                 json.dumps(opus_verdicts(self.candidates(json.loads(check.stdout)))))
                self.assertNotIn("Traceback", self.findings_call("--gpt-triage", verdicts).stderr)
            self.assertFalse([r for r in self.load_rounds() if (r.get("primary") or {}).get("independent")])
        self.review_driver = "codex"
        self.attempts(*claude_built)
        rid = self.bundle_run([], "codex")
        self.publish(rid)
        primary = self.load_rounds()[-1].get("primary") or {}
        self.assertEqual((primary.get("run"), primary.get("family"), primary.get("independent")), (rid, "codex", True))
