"""Tests for the checks before the queue starts a line, and for the reasons of the last pass under Next (ticket #921).

    python3 -m unittest discover -s plugins/harness/tests -p test_manager_checks.py

The fixtures are in manager_support.py (QueueTest): this Mac has two places, `launched` names what was started, in
order, and `placed` writes the owner's order with the queue on. `trust` writes Claude's own settings, `on_a_runner` gives
a project a self-hosted job and `runners` what GitHub lists for it. `whys` is what `list --json` says of each line of
Next, with the line as the order names it.
"""

from __future__ import annotations

import json
import os
import sys
import unittest

sys.dont_write_bytecode = True

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import fakegh  # noqa: E402
from manager_support import (  # noqa: E402
    DARK, NOW, QueueTest, ago, ahead, issue, proposed, ready, setUpModule, task, tearDownModule)
from test_runner import SELF_HOSTED, runner  # noqa: E402
from work_support import write  # noqa: E402

__all__ = ["setUpModule", "tearDownModule"]

APP, OTHER, VERIFY = "src/app.py", "src/other.py", "scripts/verify.sh"
OPEN_CLAUDE = r"(?i)\bopen claude once\b"
UNREADABLE = {"exit": 1, "stderr": "HTTP 502: Bad gateway (https://api.github.com/)\n"}


def names(path):
    """The body of a ticket that changes this file."""
    return f"## Request\nDo it.\n\n## Outline\n1. Change `{path}`.\n"


class ManagerChecks(QueueTest):
    PROJECTS = {"alpha": None, "beta": None, "gamma": None, "delta": None}

    # ----------------------------------------------------------- what is there
    def trust(self, folders):
        """Claude's own settings know these folders: {a project or a path: whether the owner trusts it}."""
        write(os.path.join(self.home, ".claude.json"), json.dumps({"projects": {
            self.projects.get(folder, folder): {"allowedTools": [], "hasTrustDialogAccepted": trusted}
            for folder, trusted in folders.items()}}))

    def on_a_runner(self, name):
        """Project `name` is on github.com and a job on its main asks for a self-hosted runner. Git may not use the
        network there, so that the fetch of a start fails at once and the start goes on from what is here."""
        main = self.projects[name]
        write(os.path.join(main, ".github", "workflows", "ci.yml"), SELF_HOSTED)
        self.git(main, "add", "-A")
        self.git(main, "commit", "-q", "-m", "Workflow")
        self.git(main, "push", "-q", "origin", "main")
        self.git(main, "config", "protocol.allow", "never")
        self.git(main, "remote", "set-url", "origin", f"https://github.com/o/{name}.git")

    def runners(self, name, *listed, **answer):
        """What GitHub answers from now on for the runners of project `name`: `listed`, or the `answer` of fakegh."""
        route, data = f"repos/o/{name}/actions/runners", self.read_json(self.scenario_of(name))
        data["calls"] = [{"contains": [route], **(answer or {"stdout_json": {
            "total_count": len(listed), "runners": listed}})},
            *(call for call in data["calls"] if call.get("contains") != [route])]
        write(self.scenario_of(name), json.dumps(data))

    def asked_for_runners(self, name):
        """How often GitHub was asked for the runners of project `name`."""
        return sum(any("actions/runners" in arg for arg in entry["argv"])
                   for entry in fakegh.log_entries(self.gh_log_of(name)))

    def alpha_20_runs(self):
        """alpha #20 has a worker; `live_github` of alpha has to have it in progress."""
        self.sessions(self.session_of(self.run_of("alpha", 20, ago(hours=1))))

    # ----------------------------------------------------------- what the list says
    def whys(self, now=NOW):
        rows = self.listing(now=now)["next"]
        self.assertEqual([row["id"] for row in rows if "why" not in row], [], "these rows of Next have no `why`")
        return {f"{row['project']}#{row['ticket']}" if row["ticket"] else row["id"]: row["why"] for row in rows}

    def assertReasons(self, found, expected):
        """Each of these lines has a reason that matches; `found` is from `whys`."""
        for line, pattern in expected.items():
            with self.subTest(line):
                self.assertRegex(found.get(line) or f"no reason for {line}: {found}", pattern)

    # ----------------------------------------------------------- the tests that the ticket names
    def test_an_untrusted_folder_is_passed_over(self):
        self.live_github("alpha", ready(21))
        self.live_github("beta", ready(9))
        self.placed("alpha#21", "beta#9")
        # A folder whose name only starts like alpha's is not its parent.
        beside = os.path.join(self.tmp, "alph")
        self.trust({"alpha": False, "beta": True, beside: True})
        self.tick()
        self.assertEqual(self.launched(), ["beta#9"])
        self.assertEqual([record["ticket"] for record in self.run_records()], [9])
        self.assertEqual(self.statuses("alpha"), {21: "ready"})
        found = self.whys()
        self.assertEqual(list(found), ["alpha#21"])
        self.assertReasons(found, {"alpha#21": OPEN_CLAUDE})
        self.assertHas(self.read_json(os.path.join(self.state, "last-pass.json")), at=NOW, started=["beta#9"],
                       held=[{"line": "alpha#21", "why": found["alpha#21"]}])

        self.trust({"alpha": True, "beta": True})
        self.tick(now=ahead(minutes=5))
        self.assertEqual(self.launched(), ["beta#9", "alpha#21"])

        for name in ("a parent folder is trusted", "the settings are damaged"):
            with self.subTest(name):
                self.setUp()
                self.live_github("alpha", ready(21))
                self.placed("alpha#21")
                self.trust({self.tmp: name.startswith("a parent"), "alpha": False})
                if name == "the settings are damaged":
                    path = os.path.join(self.home, ".claude.json")
                    with open(path, encoding="utf-8") as fh:
                        half = fh.read()[:-3]
                    write(path, half)
                self.tick()
                self.assertEqual(self.launched(), ["alpha#21"])

    def test_trust_is_only_for_claude(self):
        """This Mac does not have Codex, which is the reason of alpha's ticket, trusted or not. The chat of a stored
        task is Claude's, whatever tool its project names."""
        self.commit_settings("alpha", {"HARNESS_DRIVER": "codex"})
        self.live_github("alpha", ready(21))
        self.store("a", "waiting", ago(minutes=20), DARK)
        self.placed("task:a", "alpha#21")
        self.trust({"alpha": False})
        self.tick()
        self.assertEqual((self.launched(), self.tasks()[0]["state"]), ([], "waiting"))
        untrusted = self.whys()
        self.assertReasons(untrusted, {"task:a": OPEN_CLAUDE, "alpha#21": r"(?i)codex"})
        self.assertNotRegex(untrusted["alpha#21"], OPEN_CLAUDE)
        self.trust({"alpha": True})
        self.tick(now=ahead(minutes=5))
        self.assertEqual(self.launched(), [DARK])
        self.assertEqual(self.whys(now=ahead(minutes=5)), {"alpha#21": untrusted["alpha#21"]})

        with self.subTest("Codex hit its usage limit, so the tool is Claude"):
            self.setUp()
            self.commit_settings("alpha", {"HARNESS_DRIVER": "codex", "HARNESS_DRIVER_ORDER": "codex,claude"})
            self.live_github("alpha", ready(21))
            self.placed("alpha#21")
            self.write_budget("codex", 5)
            until = self.read_json(self.budgets_path())["codex"]["exhausted_until"]
            self.ended_run("alpha", 40, 2, outcome="usage-limit", driver="codex", venue="codex",
                           usage_limit={"at": ago(hours=2), "until": until})
            self.trust({"alpha": False})
            self.tick()
            self.assertEqual(self.launched(), [])
            self.assertReasons(self.whys(), {"alpha#21": OPEN_CLAUDE})

    def test_an_offline_runner_holds_the_project(self):
        """alpha's runner is offline and delta has none. beta's two tickets take both places, so that the line of gamma
        does not come next."""
        for name, *tickets in (("alpha", 21, 22), ("beta", 9, 10), ("gamma", 7), ("delta", 31)):
            self.on_a_runner(name)
            self.live_github(name, *map(ready, tickets))
        self.runners("alpha", runner("alpha", "offline"))
        self.runners("beta", runner("beta", "offline", called="old"), runner("beta"))
        self.runners("gamma", runner("gamma", "offline"))
        self.runners("delta")
        self.placed("alpha#21", "alpha#22", "delta#31", "beta#9", "beta#10", "gamma#7")
        self.tick()
        self.assertEqual(self.launched(), ["beta#9", "beta#10"])
        self.assertEqual({name: self.asked_for_runners(name) for name in self.PROJECTS},
                         {"alpha": 1, "beta": 1, "gamma": 0, "delta": 1})
        self.assertReasons(self.whys(), dict.fromkeys(("alpha#21", "alpha#22", "delta#31"), r"(?i)\brunner"))

        self.runners("alpha", **UNREADABLE)
        self.runners("delta", runner("delta"))
        self.machine_settings(HARNESS_MACHINE_MAX="9")
        self.tick(now=ahead(minutes=5))
        self.assertEqual(self.launched(), ["beta#9", "beta#10", "alpha#21", "alpha#22", "delta#31"])

    def test_two_workers_never_share_a_file(self):
        with self.subTest("one of them runs already"):
            self.live_github("alpha", task(20, "in-progress", body=names(APP)), ready(21, body=names(APP)),
                             ready(22, body=names(OTHER)))
            self.live_github("beta", ready(9, body=names(APP)))
            self.alpha_20_runs()
            self.machine_settings(HARNESS_MACHINE_MAX="3")
            self.placed("alpha#21", "beta#9", "alpha#22")
            self.tick()
            self.assertEqual(self.launched(), ["beta#9", "alpha#22"])
            self.assertReasons(self.whys(), {"alpha#21": r"src/app\.py|#20\b"})

            # The owner may know better.
            self.machine_settings(HARNESS_MACHINE_MAX="4")
            p = self.harness_work("dispatch", "--only", "21", cwd=self.projects["alpha"])
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            self.assertEqual(self.launched(), ["beta#9", "alpha#22", "alpha#21"])

        with self.subTest("this pass has just started one of them"):
            self.setUp()
            self.live_github("alpha", ready(21, body=names(APP)), ready(22, title=f"Split {APP}"), ready(23))
            self.placed("alpha#21", "alpha#22", "alpha#23")
            self.tick()
            self.assertEqual(self.launched(), ["alpha#21", "alpha#23"])
            self.assertReasons(self.whys(), {"alpha#22": r"src/app\.py|#21\b"})

    def test_a_file_that_most_tickets_name_does_not_count(self):
        """alpha #20 runs, #21 is next, and the other open tickets are not approved."""
        for name, others, launched in (("three of four", [VERIFY, OTHER], ["alpha#21"]),
                                       ("two of four", [OTHER, OTHER], []),
                                       ("three of three, too few to tell", [VERIFY], [])):
            with self.subTest(name):
                self.setUp()
                self.live_github("alpha", task(20, "in-progress", body=names(VERIFY)), ready(21, body=names(VERIFY)),
                                 *(proposed(n, body=names(path)) for n, path in enumerate(others, 22)))
                self.alpha_20_runs()
                self.placed("alpha#21")
                self.tick()
                self.assertEqual(self.launched(), launched)

    def test_a_used_up_subscription_is_a_reason(self):
        self.commit_settings("alpha", {"HARNESS_DRIVER": "codex"})
        write(self.budgets_path(), json.dumps({"codex": {"exhausted_until": "2026-12-31T14:00:00Z", "reason": "test"}}))
        self.live_github("alpha", ready(21))
        self.live_github("beta", ready(9))
        self.placed("alpha#21", "beta#9")
        self.tick()
        self.assertEqual(self.launched(), ["beta#9"])
        self.assertReasons(self.whys(), {"alpha#21": "14:00"})
        [row] = self.listing()["next"]
        self.assertLine(self.ok("list"), "Next", row, "14:00")

    def test_old_reasons_go_away(self):
        """`harness-manager start` makes a pass too."""
        self.live_github("alpha", issue(5, "incident"), ready(21))
        self.placed("alpha#21")
        self.assertEqual(self.whys(), {"alpha#21": None}, "no pass has been made")
        self.ok("start")
        self.assertEqual(self.launched(), [])
        self.assertReasons(self.whys(now=ahead(minutes=14)), {"alpha#21": r"(?i)\bincident\b"})
        self.assertEqual(self.whys(now=ahead(minutes=16)), {"alpha#21": None})
        [row] = self.listing(now=ahead(minutes=16))["next"]
        self.assertLine(self.ok("list", now=ahead(minutes=14)), "Next", row, "incident")
        self.assertNotIn("incident", self.ok("list", now=ahead(minutes=16)))

    # ----------------------------------------------------------- what else the definition of done says
    def test_every_reason_of_the_pass_is_shown(self):
        self.live_github("alpha", issue(5, "incident"), ready(21))
        self.live_github("beta", ready(9), ready(10), ready(11))
        self.live_github("gamma", ready(7))
        self.live_github("delta", ready(31))
        self.sessions(self.session_of(self.run_of("beta", 9, ago(hours=1))))
        p = self.harness_work("stop", "9", "--repo", self.projects["beta"])
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.sessions()
        for hours in (3, 5, 7):
            self.ended_run("beta", 10, hours, outcome="error")
        self.commit_settings("gamma", {"HARNESS_DRIVER": "codex"})
        answers = self.frozen("delta")
        write(self.scenario_of("delta"), json.dumps({"calls": [], "default": UNREADABLE}))
        self.placed("alpha#21", "beta#9", "beta#10", "gamma#7", "delta#31", "beta#11")
        self.tick()
        self.assertEqual(self.launched(), ["beta#11"])
        os.replace(answers, self.scenario_of("delta"))      # GitHub answers again when he looks
        self.assertReasons(self.whys(), {
            "alpha#21": r"(?i)\bincident\b", "beta#9": r"(?i)\bstop", "beta#10": r"(?i)\btr(y|ies)\b",
            "gamma#7": r"(?i)codex", "delta#31": r"(?i)\bread\b|\bgithub\b|\bgh\b|502"})

        # These end the pass: whatever it has not come to is left out, in the owner's order or not.
        def one_place():
            self.machine_settings(HARNESS_MACHINE_MAX="1")

        def no_place():
            one_place()
            self.live_github("gamma", task(8, "in-progress"))
            self.sessions(self.session_of(self.run_of("gamma", 8, ago(hours=1))))

        def critical_memory():
            self.tool_env["FAKESYSCTL_LEVELS"] = write(os.path.join(self.tmp, "pressure"), "4\n")

        for ends, launched, pattern in ((one_place, ["beta#9"], r"(?i)\b(full|capacity|places?)\b"),
                                        (no_place, [], r"(?i)\b(full|capacity|places?)\b"),
                                        (critical_memory, [], r"(?i)\bmemory\b")):
            with self.subTest(ends.__name__):
                self.setUp()
                self.live_github("alpha", ready(21), ready(22))
                self.live_github("beta", ready(9))
                self.placed("beta#9", "alpha#21")
                ends()
                self.tick()
                self.assertEqual(self.launched(), launched)
                self.assertReasons(self.whys(), {"alpha#21": pattern, "alpha#22": pattern})


if __name__ == "__main__":
    unittest.main()
