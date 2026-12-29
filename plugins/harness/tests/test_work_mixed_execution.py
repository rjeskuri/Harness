"""A Claude host supervising a Codex builder and a selected reviewer (#660, epic #647).

The host is the session HARNESS_DRIVER selects (Claude when unset), here a Claude session (CLAUDE_CODE_SESSION_ID,
no CODEX_THREAD_ID) that keeps the conversation while HARNESS_BUILD_DRIVER=codex and HARNESS_REVIEW_DRIVER=claude
select a Codex builder and an independent Claude reviewer (`harness-work driver --stage`, #652). The Codex writers
run through the shipped role lifecycle (#594): `role start test-author|coder` in the ticket worktree's sandbox,
`role wait` committing their changes from outside it (the commit's parent the run's `head`, the record's `driver`
codex and its `writer_owner` the launching host), `harness-red check` on the test-author's commit and `harness-red
run` on the coder's.

Pinned here, beside #653's routing (test_work_provider_routing):
- In a mixed stage, one whose selected provider (`providers.stage_provider`: the reviewer for review, the builder
  for every other stage) is not the host's family, `attempt` and `stage` record only through `--run ID` of a
  completed role run: without it (with or without `--tier`/`--effort`) they refuse, exit 1, recording nothing, so
  the host never books its own agent's work as the Codex builder's. The host's own family needs no run.
- With `--run`, the run's `driver` must be the stage's selected provider: a bundle run of the builder's family in
  place of the selected Claude reviewer, or a Claude reviewer's re-check recorded as the fix stage (fix belongs to
  the builder), is refused, exit 1, recording nothing.
- Recorded through runs, the writing stages' attempts name codex (never the host's claude) and the review the Claude
  run, so the builder families #658 reads are {codex}.
- A failed Codex wait (outcome failed) and a wait whose worktree changed branch (outcome error) commit nothing and
  leave the role's files in the worktree; `stage N code fail --run ID` answers by the Codex ladder (retry, then
  escalate gpt-6.2-sol xhigh), the entry's provider codex.

Expected routes come from docs/design.md (Codex code route gpt-6.2-sol at high for size:S risk:low; a Claude review
of a risk:low ticket opus with no effort), never from the code under test.

#667: the loop smoke's `check --builder B --reviewer R` judges a smoke run by the stages' recorded providers in the
ticket cache this flow writes (every stage but review the builder's, review the reviewer's, a passing tests and code
attempt and a review among them), never by the selection alone: the project stands in for the sandbox (its origin
seen as harness-sandbox.git) and gh answers #12 open in review with a ready PR, so only that evidence decides.

Run: python3 -m unittest discover -s plugins/harness/tests -p test_work_mixed_execution.py -v
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import work_support
from gitrepo_support import run_in_process
from test_work_driver import PROVIDER_FAKE
from work_roles_support import PLUGIN, WriterFixture
from work_support import BINS, TOOL, Keys, WorkTest, executable, tearDownModule, write

__all__ = ["setUpModule", "tearDownModule"]

SOL = "gpt-6.2-sol"
ASTRA = "gpt-6.3-astra"
HOST = "12345678-1234-4000-8000-000000000660"          # the Claude host's session
MIXED = {"HARNESS_BUILD_DRIVER": "codex", "HARNESS_REVIEW_DRIVER": "claude"}
TEST_FILE = "tests/test_widget.py"
TESTS = ("import os\nimport sys\nimport unittest\n\n"
         "sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))\n"
         "try:\n    import widget\nexcept ImportError:\n    widget = None\n\n\n"
         "class WidgetTest(unittest.TestCase):\n    def test_size(self):\n"
         "        self.assertIsNotNone(widget, 'widget.py is missing')\n"
         "        self.assertEqual(widget.size(), 3)\n")
SOURCE = "def size():\n    return 3\n"
WRITING = ("tests", "code", "fix", "ci")                # the stages whose provider built the branch (#658)
PROVIDER_BINS = {}
SMOKE = PLUGIN.parent.parent / "scripts" / "loop_smoke.py"
CODEX_READY = {"ready": True, "items": [{"name": "hooks", "ok": True, "detail": "ok"}]}
# #12 as `check --expect ready` wants it: open, in review, with an open non-draft PR from its branch and none merged
READY_FOR_REVIEW = [
    {"match": ["issue", "view", "12"], "stdout_json": {"number": 12, "state": "OPEN",
                                                       "labels": [{"name": "status:in-review"}]}},
    {"match": ["pr", "list"], "stdout_json": [{"number": 34, "state": "OPEN", "isDraft": False,
                                               "headRefName": "t/12-role"}]},
]


def setUpModule():
    work_support.setUpModule()
    PROVIDER_BINS["claude"] = executable(os.path.join(BINS["root"], "providers", "claude"),
                                         f"#!{sys.executable} -IS\n" + PROVIDER_FAKE)


def route(data):
    return data["provider"], data["tier"], data["effort"]


class MixedExecution(WriterFixture):
    """WriterFixture's ticket worktree on t/12-role and its fake Codex, under a Claude host with a Codex builder and a
    Claude reviewer; ticket #12 a size:S risk:low task."""

    ran_a_process = False

    def setUp(self):
        super().setUp()
        self.environment.pop("CODEX_THREAD_ID", None)
        self.environment.update(MIXED, CLAUDE_CODE_SESSION_ID=HOST, HARNESS_CLAUDE=PROVIDER_BINS["claude"],
                                FAKE_PROVIDER_LOG=os.path.join(self.tmp, "providers.log"))
        write(self.cache_path(), json.dumps({
            "number": 12, "title": "Size the widget", "type": "task", "size": "S", "risk": "low", "flags": [],
            "labels": ["task", "status:in-progress", "size:S", "risk:low"], "tier": "sonnet",
            "worktree": self.linked, "branch": "t/12-role", "attempts": []}))

    # ----------------------------------------------------------- the host's commands
    def host(self, *args, env=None):
        """harness-work as the host runs it: each test's first run a process, later ones in this process."""
        env = env or self.environment
        if not self.ran_a_process:
            self.ran_a_process = True
            p = WorkTest.work(self, *args, env=env)
        else:
            p = run_in_process(TOOL, args=args, cwd=self.repo, env=env)
        self.assertNotIn("Traceback", p.stderr)
        return p

    def answer(self, *args, env=None):
        p = self.host(*args, "--json", env=env)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return Keys(json.loads(p.stdout))

    def red(self, action):
        p = subprocess.run([sys.executable, str(PLUGIN / "bin/harness-red"), action, "--worktree", self.linked,
                            *(["--json"] if action == "check" else [])], cwd=self.linked, env=self.environment,
                           capture_output=True, text=True, timeout=120)
        self.assertEqual(p.returncode, 0, f"harness-red {action}: {p.stdout}{p.stderr}")
        return p

    def role(self, role, edits, final, *extra, mode="ok", code=0, during=None):
        """`role start <role> --ticket 12` with the fake Codex writing `edits` and `final` (MODE `mode`), `during()`
        before `role wait --json`, whose exit must be `code`: the settled record."""
        self.environment.update(EDITS=json.dumps(edits), FINAL=final, MODE=mode)
        start = self.start(role, *extra)
        self.assertEqual(start.returncode, 0, start.stdout + start.stderr)
        if during:
            during()
        end = self.invoke("wait", json.loads(start.stdout)["id"], "--timeout", "10", "--json")
        self.assertNotIn("Traceback", end.stderr)
        self.assertEqual(end.returncode, code, end.stdout + end.stderr)
        return json.loads(end.stdout)

    def bundle_run(self, tag, driver, stage):
        """A completed read-only bundle reviewer run of `driver` for #12's `stage`, as the launcher records it."""
        rid = f"20261208T120000Z-12-reviewer-{tag}"
        folder = os.path.join(self.home, ".claude", "harness", "runs", rid)
        model, effort, observed = (("opus", None, "claude-opus-5-5") if driver == "claude" else (ASTRA, "high", None))
        write(str(Path(self.cache_path()).parents[1] / "roles" / f"{rid}.json"), json.dumps({
            "id": rid, "ticket": 12, "role": "reviewer", "stage": stage, "driver": driver, "model": model,
            "effort": effort, "observed_model": observed, "sandbox": "read-only", "cwd": folder,
            "log": os.path.join(folder, "events.jsonl"), "output": os.path.join(folder, "output.txt"),
            "started_at": "2026-12-08T12:00:00Z", "ended_at": "2026-12-08T12:10:00Z", "exit": 0, "outcome": "ok",
            "error": None}))
        return rid

    # ----------------------------------------------------------- what the record says
    def head(self):
        return self.git(self.linked, "rev-parse", "HEAD")

    def changed(self):
        return set(self.git(self.linked, "diff", "--name-only", "HEAD").split()
                   + self.git(self.linked, "ls-files", "--others", "--exclude-standard").split())

    def attempts(self):
        return [Keys(a) for a in self.read_json(self.cache_path())["attempts"]]

    def assertCommitted(self, record, edits):
        """`role wait` committed exactly `edits` on t/12-role from outside the sandbox, on the run's own head."""
        head = self.head()
        self.assertEqual(record["commit"], head)
        self.assertEqual(self.git(self.linked, "log", "-1", "--format=%P"), record["head"])
        self.assertEqual(self.git(self.linked, "symbolic-ref", "--short", "HEAD"), "t/12-role")
        self.assertEqual(set(self.git(self.linked, "show", "--name-only", "--format=", "HEAD").split()), set(edits))
        self.assertEqual(self.changed(), set())

    def assertRefused(self, *args, env=None):
        before = Path(self.cache_path()).read_bytes()
        p = self.host(*args, "--json", env=env)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertEqual(Path(self.cache_path()).read_bytes(), before, "nothing recorded")

    # ----------------------------------------------------------- the loop smoke's verdict (#667)
    ran_the_smoke = False

    def fresh_ticket(self, base):
        """#12 with no attempt recorded and its worktree back on `base`, as a new smoke ticket starts."""
        self.git(self.linked, "reset", "-q", "--hard", base)
        self.git(self.linked, "clean", "-qfd")
        cache = self.read_json(self.cache_path())
        cache["attempts"] = []
        write(self.cache_path(), json.dumps(cache))

    def smoke(self, builder, reviewer):
        """`loop_smoke.py check --ticket 12 --expect ready --builder B --reviewer R --json` with this project as the
        sandbox: its origin seen as harness-sandbox.git and gh answering READY_FOR_REVIEW, for the check only. Each
        test's first check is a process of its own. (exit code, {check name: ok})."""
        link = os.path.join(self.tmp, "remote", "harness-sandbox.git")
        if not os.path.lexists(link):
            os.makedirs(os.path.dirname(link), exist_ok=True)
            os.symlink(self.origin, link)
        with open(self.scenario_path, encoding="utf-8") as fh:
            saved = fh.read()
        scenario = json.loads(saved)
        write(self.scenario_path, json.dumps(dict(scenario, calls=READY_FOR_REVIEW + scenario.get("calls", []))))
        self.git(self.repo, "remote", "set-url", "origin", link)
        args = ("check", "--sandbox", self.repo, "--ticket", "12", "--expect", "ready", "--builder", builder,
                "--reviewer", reviewer, "--json")
        try:
            if self.ran_the_smoke:
                p = run_in_process(SMOKE, args=args, cwd=self.tmp, env=self.environment)
            else:
                self.ran_the_smoke = True
                p = subprocess.run([sys.executable, str(SMOKE), *args], cwd=self.tmp, env=self.environment,
                                   capture_output=True, text=True, timeout=120)
        finally:
            self.git(self.repo, "remote", "set-url", "origin", self.origin)
            write(self.scenario_path, saved)
        self.assertNotIn("Traceback", p.stderr)
        try:
            checks = {c["name"]: c["ok"] for c in json.loads(p.stdout)["checks"]}
        except (ValueError, KeyError, TypeError):
            checks = {}
        return p.returncode, checks, p.stdout + p.stderr

    def assertSmoke(self, builder, reviewer, passes):
        """The smoke for a `builder` builder and a `reviewer` reviewer passes (exit 0) or fails (exit 1) on the
        recorded providers alone: the issue and PR checks pass either way."""
        code, checks, said = self.smoke(builder, reviewer)
        self.assertEqual((code, checks.get("issue"), checks.get("pr"), checks.get("providers")),
                         (0 if passes else 1, True, True, passes), (builder, reviewer, said))

    # ----------------------------------------------------------- the flow
    def test_claude_host_runs_codex_tests_code_and_independent_review(self):
        preview = self.answer("driver", "--stage", "code", "--ticket", "12")
        self.assertEqual((preview["host"], preview["builder"], preview["reviewer"], preview["independent_required"],
                          preview["satisfied"]), ("claude", "codex", "claude", True, True))

        # Codex writes the tests; the host's wait commits them and harness-red proves them red on that commit
        author = self.role("test-author", {TEST_FILE: TESTS}, "Add widget tests\n", "--stage", "tests")
        self.assertEqual((author["outcome"], author["driver"], author["model"]), ("ok", "codex", SOL))
        self.assertEqual(author["writer_owner"], {"CLAUDE_CODE_SESSION_ID": HOST})
        self.assertCommitted(author, {TEST_FILE: TESTS})
        self.assertEqual(json.loads(self.red("check").stdout)["test_files"], [TEST_FILE])
        tests = self.answer("stage", "12", "tests", "pass", "--run", author["id"])
        self.assertEqual((route(tests), tests["observed_model"], tests["next"]), (("codex", SOL, "high"), None, "code"))

        # Codex writes the source on the red commit; the wait commits it and the ticket's own tests pass
        coder = self.role("coder", {"widget.py": SOURCE}, "Implement widget size\n", "--stage", "code")
        self.assertEqual((coder["outcome"], coder["driver"], coder["head"]), ("ok", "codex", author["commit"]))
        self.assertEqual(coder["writer_owner"], {"CLAUDE_CODE_SESSION_ID": HOST})
        self.assertCommitted(coder, {"widget.py": SOURCE})
        self.red("run")
        code = self.answer("stage", "12", "code", "pass", "--run", coder["id"])
        self.assertEqual((route(code), code["observed_model"], code["next"]), (("codex", SOL, "high"), None, "review"))

        # the selected Claude reviewer's bundle run records the review
        review = self.answer("attempt", "12", "review", "pass", "--run", self.bundle_run("claude", "claude", "review"))
        self.assertEqual((route(review), review["observed_model"]), (("claude", "opus", None), "claude-opus-5-5"))
        entries = self.attempts()
        self.assertEqual([(e["stage"], e["provider"]) for e in entries],
                         [("tests", "codex"), ("code", "codex"), ("review", "claude")])
        self.assertEqual({e["provider"] for e in entries if e["stage"] in WRITING}, {"codex"},
                         "the builder families #658 reads: the host's claude never stands in for the Codex builder")

        # the host cannot book its own work as the Codex builder's, nor replace a selected provider by a run
        codex_review = self.bundle_run("codex", "codex", "review")
        claude_recheck = self.bundle_run("recheck", "claude", "fix")
        for row, args in (
            ("the tests stage without a run", ("stage", "12", "tests", "pass")),
            ("the code stage without a run", ("stage", "12", "code", "pass")),
            ("the Codex route named without a run", ("stage", "12", "code", "pass", "--tier", SOL, "--effort", "high")),
            ("a failed code stage without a run", ("attempt", "12", "code", "fail")),
            ("the builder's family in place of the selected Claude reviewer",
             ("attempt", "12", "review", "pass", "--run", codex_review)),
            ("a Claude reviewer's re-check recorded as the Codex builder's fix",
             ("attempt", "12", "fix", "fail", "--run", claude_recheck)),
        ):
            with self.subTest(row=row):
                self.assertRefused(*args)

        # the host's own family needs no run: the selected Claude reviewer here, every stage with no driver settings
        unset = {k: v for k, v in self.environment.items() if k not in MIXED}
        for row, args, env, expected in (
            ("an unusable Claude review", ("attempt", "12", "review", "fail"), None, ("claude", "opus", "high")),
            ("no builder or reviewer setting", ("attempt", "12", "code", "fail"), unset, ("claude", "sonnet", "high")),
        ):
            with self.subTest(row=row):
                self.assertEqual(route(self.answer(*args, env=env)), expected)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "providers.log")), "a provider CLI got a prompt")

    def test_mixed_role_failure_keeps_caps_and_dirty_evidence(self):
        # the red tests on the ticket branch, as a test-author's commit and harness-red check leave them
        write(os.path.join(self.linked, TEST_FILE), TESTS)
        self.git(self.linked, "add", "-A")
        self.git(self.linked, "commit", "-qm", "Add widget tests")
        self.red("check")
        before = self.head()

        def change_branch():                # the worktree leaves the ticket branch while the role runs
            self.git(self.linked, "switch", "-q", "-c", "t/12-other")

        for row, edits, mode, during, outcome, answer in (
            ("a failed Codex coder", {"widget.py": SOURCE, "lib/helpers.py": "VALUE = 3\n"}, "error", None, "failed",
             (1, "retry", None, None)),
            ("a worktree that changed branch", {"widget.py": "def size():\n    return 4\n"}, "ok", change_branch,
             "error", (2, "escalate", SOL, "xhigh")),
        ):
            with self.subTest(row=row):
                self.git(self.linked, "reset", "-q", "--hard")
                self.git(self.linked, "clean", "-qfd")
                record = self.role("coder", edits, "Implement widget size\n", "--stage", "code", mode=mode, code=1,
                                   during=during)
                self.assertEqual((record["outcome"], record["driver"]), (outcome, "codex"))
                self.assertEqual(self.head(), before, "nothing committed")
                self.assertEqual(self.git(self.linked, "diff", "--cached", "--name-only"), "", "nothing staged")
                self.assertEqual(self.changed(), set(edits), "the role's files stay as it left them")
                for rel, text in edits.items():
                    self.assertEqual(Path(self.linked, rel).read_text(), text)
                if during:
                    self.git(self.linked, "switch", "-q", "t/12-role")
                data = self.answer("stage", "12", "code", "fail", "--run", record["id"])
                self.assertEqual((route(data), data["failures"], data["action"], data["next_tier"],
                                  data["next_effort"], data["next"]), (("codex", SOL, "high"), *answer, "code"))

        # the host's own agent never takes the failed Codex stage over: without a run nothing is recorded
        self.assertEqual([(e["stage"], e["result"], e["provider"]) for e in self.attempts()],
                         [("code", "fail", "codex"), ("code", "fail", "codex")])
        for row, result in (("passing it", "pass"), ("failing it again", "fail")):
            with self.subTest(row=f"the host {row} without a run"):
                self.assertRefused("stage", "12", "code", result)

    def test_supported_combinations_require_real_role_evidence(self):
        """The smoke passes a route only on the providers its stages recorded. The default Claude host's own stages
        pass the default smoke and fail one that asked for a Codex builder (the selection reached no stage: host-only
        switching). A Claude host's Codex test-author and coder runs with an independent Claude review, and a Codex
        host's own stages with one, pass a Codex-builder, Claude-reviewer smoke; the former fails a smoke expecting a
        Codex reviewer. No smoke passes with no Gemini review recorded (its gate refuses one), with an unavailable
        Codex builder (no role run, nothing recorded), or with a Codex coder stopped by its usage limit (its edits
        left uncommitted, only a failed code attempt beside passing tests and review)."""
        base = self.head()
        unset = {k: v for k, v in self.environment.items() if k not in MIXED}
        codex_host = dict(unset, HARNESS_DRIVER="codex", CODEX_THREAD_ID="fixture-main-codex",
                          HARNESS_REVIEW_DRIVER="claude")
        codex_host.pop("CLAUDE_CODE_SESSION_ID", None)
        gemini = dict(unset, HARNESS_REVIEW_DRIVER="gemini", HARNESS_AGY=os.path.join(self.tmp, "no-agy"))

        with self.subTest("the default Claude host's own stages"):
            for stage in ("tests", "code", "review"):
                self.assertEqual(route(self.answer("attempt", "12", stage, "pass", env=unset))[0], "claude")
            self.assertSmoke("claude", "claude", True)
            self.assertSmoke("codex", "claude", False)

        with self.subTest("a Claude host's Codex roles and an independent Claude review"):
            self.fresh_ticket(base)
            author = self.role("test-author", {TEST_FILE: TESTS}, "Add widget tests\n", "--stage", "tests")
            self.answer("stage", "12", "tests", "pass", "--run", author["id"])
            coder = self.role("coder", {"widget.py": SOURCE}, "Implement widget size\n", "--stage", "code")
            self.answer("stage", "12", "code", "pass", "--run", coder["id"])
            self.answer("attempt", "12", "review", "pass", "--run", self.bundle_run("smoke", "claude", "review"))
            self.answer("attempt", "12", "ci", "pass")          # finish's CI result: the builder's, without a run
            self.assertSmoke("codex", "claude", True)
            self.assertSmoke("codex", "codex", False)

        with self.subTest("a Codex host's own stages and an independent Claude review"):
            self.fresh_ticket(base)
            for stage in ("tests", "code"):
                self.assertEqual(route(self.answer("attempt", "12", stage, "pass", env=codex_host))[0], "codex")
            self.answer("attempt", "12", "review", "pass", "--run", self.bundle_run("codex-host", "claude", "review"),
                        env=codex_host)
            self.assertSmoke("codex", "claude", True)

        with self.subTest("the Gemini reviewer behind its gate"):
            self.fresh_ticket(base)
            for stage in ("tests", "code"):
                self.answer("attempt", "12", stage, "pass", env=gemini)
            self.assertRefused("attempt", "12", "review", "pass", "--run",
                               self.bundle_run("gemini", "gemini", "review"), env=gemini)
            self.assertSmoke("claude", "gemini", False)

        with self.subTest("an unavailable Codex builder"):
            self.fresh_ticket(base)
            self.reply.write_text(json.dumps({"ready": False, "items": [
                {"name": "hooks", "ok": False, "detail": "not installed"}]}))
            self.environment.update(EDITS=json.dumps({TEST_FILE: TESTS}), FINAL="Add widget tests\n", MODE="ok")
            start = self.start("test-author", "--stage", "tests")
            self.reply.write_text(json.dumps(CODEX_READY))
            self.assertNotEqual(start.returncode, 0, start.stdout + start.stderr)
            self.assertRefused("stage", "12", "tests", "pass")
            self.assertSmoke("codex", "claude", False)

        with self.subTest("a Codex coder stopped by its usage limit"):
            self.fresh_ticket(base)
            author = self.role("test-author", {TEST_FILE: TESTS}, "Add widget tests\n", "--stage", "tests")
            self.answer("stage", "12", "tests", "pass", "--run", author["id"])
            coder = self.role("coder", {"widget.py": SOURCE}, "Implement widget size\n", "--stage", "code",
                              mode="quota", code=1)
            self.assertEqual((coder["outcome"], self.changed()), ("usage-limit", {"widget.py"}))
            self.answer("stage", "12", "code", "fail", "--run", coder["id"])
            self.answer("attempt", "12", "review", "pass", "--run", self.bundle_run("after-limit", "claude", "review"))
            self.assertSmoke("codex", "claude", False)
