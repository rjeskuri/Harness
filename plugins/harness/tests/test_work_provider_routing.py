"""Stage tiers and retries routed by the executing provider (#653, epic #647).

`harness-board tier N [--stage review] --json` and `harness-work attempt|stage N STAGE pass|fail --json` pick the
provider of a stage as `harness-work driver --stage` previews it (#652): every non-review stage the builder
(HARNESS_BUILD_DRIVER, else HARNESS_DRIVER), the review stage the reviewer (HARNESS_REVIEW_DRIVER, else the builder's
family). Both commands answer with that `provider` and the same tier and effort, and the attempt entry records it.
`--run ID` takes the identity of a completed supervised role run from its record (repos/<key>/roles/<ID>.json): its
`driver`, its requested `model` and `effort`. `observed_model` is runtime evidence only: the record's own nonblank
`observed_model`, else null.

Expected routes come from the ticket's rulings, never from the code under test: a Claude stage by the labels
(work_support.route_of: S+low non-bug sonnet, else opus, xhigh for size:L or risk:high; reviews opus, xhigh for
risk:high) under the project's HARNESS_CODE_TIER / HARNESS_CODE_EFFORT / HARNESS_REVIEW_TIER; a Codex stage
gpt-6.2-sol for code and gpt-6-astra for review at high (xhigh for size:L or risk:high on code, risk:high on review),
whatever the Claude settings say; a Gemini stage no route while its capability is unverified. Escalation:
work_support.escalation_of for Claude, a Codex model to the same model at xhigh, never fable. The failure count is
per stage, whichever provider ran each attempt.

#660: a stage whose provider is not the host's family (HARNESS_DRIVER, Claude when unset) records only through
`--run`, and a run records only the stage its own provider was selected for; test_work_mixed_execution pins both.
So a mixed stage's attempt here is a run launched at the board's route, and a Codex run records under a Codex
builder.

Choices the rulings left open, fixed here:
- `--run` beside `--tier` or `--effort` is refused like a bad run, exit 1 (harness_lib.cli.Parser's usage exit
  included); nothing is recorded.
- A Claude attempt entry holds no `driver` key (as today); a Codex one keeps `driver: "codex"`.

Provider CLIs are test_work_driver's read-only stand-in (logged in; any prompt fails and is logged), so the reviewer
selection's provider-status probes never reach a real CLI.

Run: python3 -m unittest discover -s plugins/harness/tests -p test_work_provider_routing.py -v
"""
from __future__ import annotations

import json
import os
import subprocess
import sys

import work_support
from gitrepo_support import run_in_process
from test_work_driver import PROVIDER_FAKE
from work_support import (
    BINS,
    TOOL,
    CopiedProject,
    Keys,
    RowsInProcess,
    WorkTest,
    escalation_of,
    executable,
    route_of,
    tearDownModule,
    write,
)

__all__ = ["setUpModule", "tearDownModule"]

BOARD = os.path.join(os.path.dirname(TOOL), "harness-board")
SOL = "gpt-6.2-sol"
ASTRA = "gpt-6.3-astra"
# A Claude host whose code stages a Codex builder runs and whose review a Claude reviewer runs.
MIXED = {"HARNESS_DRIVER": "claude", "HARNESS_BUILD_DRIVER": "codex", "HARNESS_REVIEW_DRIVER": "claude"}
PROVIDER_BINS = {}


def setUpModule():
    work_support.setUpModule()
    folder = os.path.join(BINS["root"], "providers")
    for name in ("claude", "codex", "agy"):
        PROVIDER_BINS[name] = executable(os.path.join(folder, name), f"#!{sys.executable} -IS\n" + PROVIDER_FAKE)


def route(data):
    return data["provider"], data["tier"], data["effort"]


class ProviderRouting(RowsInProcess, CopiedProject, WorkTest):
    board_ran_a_process = False      # each test's first harness-board run is a process of its own, as harness-work's

    def env(self, **extra):
        """WorkTest's environment with every provider CLI the logged-in stand-in."""
        values = dict(HARNESS_CLAUDE=PROVIDER_BINS["claude"], HARNESS_CODEX=PROVIDER_BINS["codex"],
                      HARNESS_AGY=PROVIDER_BINS["agy"], FAKE_PROVIDER_LOG=os.path.join(self.tmp, "providers.log"))
        values.update(extra)
        return super().env(**values)

    def settings(self, values):
        """The project's routing settings, as the owner keeps them in .claude/settings.json."""
        write(os.path.join(self.repo, ".claude", "settings.json"), json.dumps({"env": values}))

    def put_ticket(self, kind, size, risk, tier=None, n=12):
        """Ticket n's cache as `harness-board show` writes it: labels, type, size, risk and the effective tier
        (HARNESS_CODE_TIER when the project sets it, `tier` here, else the labels')."""
        labels = [kind, "status:in-progress", f"size:{size}", f"risk:{risk}"]
        write(self.cache_path(n), json.dumps({"number": n, "title": "Route stages", "type": kind, "size": size,
                                              "risk": risk, "flags": [], "labels": labels,
                                              "tier": tier or route_of(kind, size, risk)[0], "attempts": []}))

    def attempts(self, n=12):
        return [Keys(a) for a in self.read_json(self.cache_path(n))["attempts"]]

    def board(self, *args, env=None, n=12):
        argv = ["tier", str(n), "--json", *args]
        if not self.board_ran_a_process:
            self.board_ran_a_process = True
            p = subprocess.run([sys.executable, BOARD, *argv], cwd=self.repo, env=env or self.env(),
                               capture_output=True, text=True, timeout=120)
        else:
            p = run_in_process(BOARD, args=argv, cwd=self.repo, env=env or self.env())
        self.assertNotIn("Traceback", p.stderr)
        return p

    def tier(self, *args, env=None):
        p = self.board(*args, env=env)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return Keys(json.loads(p.stdout))

    def answer(self, *args, env=None):
        return Keys(self.ok_json(*args, "--json", env=env))

    def role_run(self, tag, **fields):
        """A completed supervised role run's record (roles.py) for ticket 12: by default a Codex coder's code run at
        gpt-6.2-sol high, ended ok, with no runtime evidence of the model that answered."""
        rid = f"20261206T120000Z-12-run-{tag}"
        folder = os.path.join(self.home, ".claude", "harness", "runs", rid)
        record = {"id": rid, "ticket": 12, "role": "coder", "stage": "code", "driver": "codex", "model": SOL,
                  "effort": "high", "sandbox": "workspace-write", "cwd": self.repo,
                  "log": os.path.join(folder, "events.jsonl"), "output": os.path.join(folder, "output.txt"),
                  "started_at": "2026-12-06T12:00:00Z", "ended_at": "2026-12-06T12:20:00Z", "exit": 0,
                  "outcome": "ok", "error": None}
        record.update(fields)
        write(os.path.join(self.home, ".claude", "harness", "repos", self.key, "roles", rid + ".json"),
              json.dumps(record))
        return rid

    def assertDriverMark(self, data):
        """`driver: "codex"` exactly when the provider is codex, the mark legacy readers replay attempts by."""
        self.assertEqual(data.get("driver") == "codex", data["provider"] == "codex", dict(data))

    # ----------------------------------------------------------- broad: one selection for board and attempt
    def test_board_and_attempt_agree_for_mixed_stages(self):
        # (row, driver settings, project routing settings, labels, code route, review route)
        for row, drivers, routing, labels, code, review in (
            ("claude host, codex builder, claude reviewer", MIXED, {}, ("task", "S", "low"),
             ("codex", SOL, "high"), ("claude", "opus", "high")),
            ("claude code settings never reach the codex builder", MIXED,
             {"HARNESS_CODE_TIER": "sonnet", "HARNESS_CODE_EFFORT": "low"}, ("task", "S", "high"),
             ("codex", SOL, "xhigh"), ("claude", "opus", "xhigh")),
            ("the claude reviewer keeps HARNESS_REVIEW_TIER", MIXED, {"HARNESS_REVIEW_TIER": "sonnet"},
             ("bug", "M", "low"), ("codex", SOL, "high"), ("claude", "sonnet", "high")),
            ("codex host, claude builder: the host does not route", {"HARNESS_DRIVER": "codex",
                                                                     "HARNESS_BUILD_DRIVER": "claude"}, {},
             ("task", "S", "low"), ("claude", "sonnet", "high"), ("claude", "opus", "high")),
        ):
            with self.subTest(row=row):
                self.settings(routing)
                self.put_ticket(*labels, tier=routing.get("HARNESS_CODE_TIER"))
                env = self.env(**drivers)
                board_code, board_review = self.tier(env=env), self.tier("--stage", "review", env=env)
                self.assertEqual(route(board_code), code)
                self.assertEqual(route(board_review), review)
                # the host's own family records its route; another family's stage only a run of it at that route (#660)
                answers = []
                for verb, stage, role, expected in (("stage", "code", "coder", code),
                                                    ("attempt", "review", "reviewer", review)):
                    args = [verb, "12", stage, "pass"]
                    if expected[0] != drivers["HARNESS_DRIVER"]:
                        before = self.attempts()
                        p = self.work(*args, "--json", env=env)
                        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
                        self.assertEqual(self.attempts(), before)
                        provider, tier, effort = expected
                        tag = f"{len(self.attempts())}-{row.split(',')[0].replace(' ', '-')}-{stage}"
                        args += ["--run", self.role_run(tag, role=role, stage=stage, driver=provider, model=tier,
                                                        effort=effort, sandbox="read-only" if role == "reviewer"
                                                        else "workspace-write")]
                    answers.append(self.answer(*args, env=env))
                staged, reviewed = answers
                self.assertEqual(route(staged), code)
                self.assertEqual(staged["next"], "review")
                self.assertEqual(route(reviewed), review)
                entries = self.attempts()
                self.assertEqual([route(e) for e in entries], [code, review])
                for data in (board_code, board_review, *entries):
                    self.assertDriverMark(data)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "providers.log")), "a provider got a prompt")

    def test_claude_overrides_and_small_task_routing_survive(self):
        # A Claude builder with an independent Codex reviewer: the code stage keeps the labels and the project's
        # Claude settings, the review goes to Codex untouched by them, and no escalation reaches fable.
        env = self.env(HARNESS_REVIEW_DRIVER="codex")
        opus_pref = {"HARNESS_CODE_TIER": "opus"}
        okinawa = {"HARNESS_CODE_TIER": "opus", "HARNESS_CODE_EFFORT": "xhigh", "HARNESS_REVIEW_TIER": "opus"}
        answers = []
        # (row, project routing settings, labels, code route (tier, effort, from); None: the labels' route)
        for row, routing, labels, expected in (
            ("small low-risk task", {}, ("task", "S", "low"), None),
            ("small low-risk bug", {}, ("bug", "S", "low"), None),
            ("large task", {}, ("task", "L", "low"), None),
            ("the owner's opus preference", opus_pref, ("task", "S", "low"), ("opus", "high", "HARNESS_CODE_TIER")),
            ("opus xhigh by the project", okinawa, ("task", "S", "low"), ("opus", "xhigh", "HARNESS_CODE_TIER")),
        ):
            with self.subTest(row=row):
                self.settings(routing)
                self.put_ticket(*labels, tier=routing.get("HARNESS_CODE_TIER"))
                labels_tier, labels_effort = route_of(*labels)
                tier, effort, frm = expected or (labels_tier, labels_effort, "labels")
                found = self.tier(env=env)
                self.assertEqual((found["provider"], found["tier"], found["effort"], found["from"],
                                  found["labels_tier"]), ("claude", tier, effort, frm, labels_tier))
                self.assertEqual(route(self.tier("--stage", "review", env=env)), ("codex", ASTRA, "high"))
                first = self.answer("attempt", "12", "code", "fail", env=env)
                second = self.answer("attempt", "12", "code", "fail", env=env)
                self.assertEqual((route(first), first["action"]), (("claude", tier, effort), "retry"))
                nxt = escalation_of(tier, effort)
                self.assertEqual((route(second), second["failures"], second["action"], second["next_tier"],
                                  second["next_effort"]),
                                 (("claude", tier, effort), 2, "escalate" if nxt else "park", *(nxt or (None, None))))
                answers += [first, second]
        self.assertNotIn("fable", json.dumps(answers))

    def test_attempt_uses_run_identity_and_keeps_caps(self):
        env = self.env()       # a Claude host and builder
        # the builder switched to Codex: its stages record through its runs (#660), the run's record saying which
        # Codex model and effort ran
        to_codex = self.env(HARNESS_BUILD_DRIVER="codex")
        self.put_ticket("task", "S", "low")
        claude = self.answer("attempt", "12", "code", "fail", env=env)
        self.assertEqual((route(claude), claude["action"]), (("claude", "sonnet", "high"), "retry"))
        # the run's identity, and its ladder, decide the second failure; the count runs on across the provider change
        codex = self.answer("stage", "12", "code", "fail", "--run", self.role_run("a1"), env=to_codex)
        self.assertEqual((route(codex), codex["failures"], codex["action"], codex["next_tier"], codex["next_effort"],
                          codex["next"]), (("codex", SOL, "high"), 2, "escalate", SOL, "xhigh", "code"))
        entries = self.attempts()
        self.assertEqual([route(e) for e in entries], [("claude", "sonnet", "high"), ("codex", SOL, "high")])
        for entry in entries:
            self.assertDriverMark(entry)

        # refused, exit 1 and nothing recorded (rows that pass before #653 only because --run is unknown there)
        good = self.role_run("ok")
        for row, rid, extra in (
            ("no such run", "20261206T120000Z-12-run-missing", []),
            ("another ticket's run", self.role_run("t13", ticket=13), []),
            ("a reviewer's run for the code stage", self.role_run("rev", role="reviewer", stage=None, model=ASTRA,
                                                                  sandbox="read-only"), []),
            ("a run of another stage", self.role_run("fix", stage="fix"), []),
            ("a run not yet ended", self.role_run("live", ended_at=None, exit=None, outcome=None), []),
            ("--run with --tier", good, ["--tier", "opus"]),
            ("--run with --effort", good, ["--effort", "low"]),
        ):
            with self.subTest(row=row):
                p = self.work("attempt", "12", "code", "fail", "--run", rid, *extra, "--json", env=to_codex)
                self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
                self.assertEqual(self.attempts(), entries)
        with self.subTest(row="control: the valid run records"):
            self.assertEqual(route(self.answer("attempt", "12", "code", "pass", "--run", good, env=to_codex)),
                             ("codex", SOL, "high"))

        # the fix cap (retry, then park) holds across a provider change in separate processes
        self.put_ticket("task", "S", "low")
        p = WorkTest.work(self, "attempt", "12", "fix", "fail", "--json", env=env)
        self.assertEqual(p.returncode, 0, p.stderr)
        first = Keys(json.loads(p.stdout))
        self.assertEqual((first["provider"], first["failures"], first["action"]), ("claude", 1, "retry"))
        p = WorkTest.work(self, "attempt", "12", "fix", "fail", "--run", self.role_run("f1", stage="fix"), "--json",
                          env=to_codex)
        self.assertEqual(p.returncode, 0, p.stderr)
        second = Keys(json.loads(p.stdout))
        self.assertEqual((route(second), second["failures"], second["action"], second["next_tier"]),
                         (("codex", SOL, "high"), 2, "park", None))

    def test_requested_model_is_not_observed_identity(self):
        # observed_model is runtime evidence only: never the --tier asked for, the run's requested model or a route
        self.settings({"HARNESS_CODE_TIER": "opus"})
        self.put_ticket("task", "S", "low", tier="opus")
        codex = {"HARNESS_BUILD_DRIVER": "codex"}      # a Codex run records under a Codex builder (#660)
        for row, drivers, args, tier, observed in (
            ("a routed attempt", {}, [], "opus", None),
            ("an explicit --tier", {}, ["--tier", "sonnet", "--effort", "high"], "sonnet", None),
            ("a run without runtime evidence", codex, ["--run", self.role_run("plain")], SOL, None),
            ("a run with a blank observed model", codex, ["--run", self.role_run("blank", observed_model=" ")], SOL,
             None),
            ("a run that observed its model", codex,
             ["--run", self.role_run("seen", observed_model="gpt-6.2-sol-2026-11")], SOL, "gpt-6.2-sol-2026-11"),
        ):
            with self.subTest(row=row):
                data = self.answer("attempt", "12", "code", "pass", *args, env=self.env(**drivers))
                entry = self.attempts()[-1]
                self.assertEqual((data["tier"], data["observed_model"]), (tier, observed))
                self.assertEqual((entry["tier"], entry["observed_model"]), (tier, observed))

    def test_gemini_stage_has_no_route(self):
        # Gemini's capability is unverified: its stages get no route and no other family stands in
        self.put_ticket("task", "S", "low")
        gemini = {"HARNESS_BUILD_DRIVER": "gemini"}
        run = self.role_run("gem", driver="gemini", model="gemini-3-pro")
        for row, drivers, board_args, attempt_args in (
            ("a gemini builder's code stage", gemini, [], ["code", "pass"]),
            ("a gemini builder's review, its reviewer by family", gemini, ["--stage", "review"], ["review", "pass"]),
            ("a gemini role run", {}, None, ["code", "pass", "--run", run]),
        ):
            with self.subTest(row=row):
                env = self.env(**drivers)
                if board_args is not None:
                    p = self.board(*board_args, env=env)
                    self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
                p = self.work("attempt", "12", *attempt_args, "--json", env=env)
                self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
                self.assertEqual(self.attempts(), [])
        with self.subTest(row="control: a claude builder"):
            self.assertEqual(route(self.answer("attempt", "12", "code", "pass")), ("claude", "sonnet", "high"))
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "providers.log")), "a provider got a prompt")
