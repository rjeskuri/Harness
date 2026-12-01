"""Driver selection, dispatch admission and the project data policy (#555)."""
from __future__ import annotations

import json
import os
import sys
from unittest.mock import patch

from work_support import (
    AUTODISPATCH,
    HERE,
    CopiedProject,
    ProjectsTest,
    RowsInProcess,
    WorkTest,
    issue,
    ready_row,
    setUpModule,
    tearDownModule,
    write,
)

__all__ = ["setUpModule", "tearDownModule"]

def settings(root, values, name="settings.json"):
    write(os.path.join(root, ".claude", name), json.dumps({"env": values}))


class Driver(RowsInProcess, CopiedProject, WorkTest):
    def project_settings(self, values):
        settings(self.repo, values)
        self.git(self.repo, "add", ".claude/settings.json")
        self.git(self.repo, "commit", "--allow-empty", "-qm", "Project settings")

    def test_default_is_claude(self):
        self.assertEqual(self.ok_json("driver", "--json"),
                         {"driver": "claude", "from": "default", "value": None, "problem": None})

    def test_precedence_environment_project_machine(self):
        linked = os.path.join(self.tmp, "linked")
        self.git(self.repo, "worktree", "add", "-qb", "linked", linked)
        settings(linked, {"HARNESS_DRIVER": "wrong checkout"})
        for environment, project, machine, source, raw in (
            (" ", "", " Codex ", "machine", " Codex "),
            ("", " ClAuDe ", "codex", "project", " ClAuDe "),
            (" CODEX ", "claude", "gpt", "environment", " CODEX "),
        ):
            with self.subTest(source=source):
                self.project_settings({"HARNESS_DRIVER": project})
                settings(self.home, {"HARNESS_DRIVER": machine})
                p = self.work("driver", "--repo", linked, "--json", env=self.env(HARNESS_DRIVER=environment))
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertEqual(json.loads(p.stdout), {"from": source, "driver": raw.strip().lower(),
                                                        "value": raw, "problem": None})

    def test_project_driver_and_data_consent_require_committed_settings(self):
        settings(self.repo, {"HARNESS_DRIVER": "codex"})
        self.assertEqual(self.ok_json("driver", "--json")["from"], "default")
        self.project_settings({"HARNESS_DRIVER": "codex", "HARNESS_SENSITIVE_PATHS": "private/**"})
        settings(self.repo, {"HARNESS_DRIVER": "claude", "HARNESS_CODEX_DATA": "allow"})
        self.assertEqual(self.ok_json("driver", "--json")["driver"], "codex")
        with patch.object(sys, "path", [os.path.join(os.path.dirname(HERE), "lib"), *sys.path]):
            from harness_lib.drivers import codex_refusal
        with patch.dict(os.environ, self.env(), clear=True):
            self.assertIn("HARNESS_SENSITIVE_PATHS", codex_refusal(self.repo))

    def test_settings_local_is_ignored(self):
        settings(self.repo, {"HARNESS_DRIVER": "codex"}, "settings.local.json")
        self.assertEqual(self.ok_json("driver", "--json")["from"], "default")

    def test_invalid_value_refuses(self):
        env = self.env(HARNESS_DRIVER="gpt")
        self.assertOneLineError(self.work("driver", env=env), "HARNESS_DRIVER='gpt'")
        p = self.work("driver", "--json", env=env)
        self.assertEqual(p.returncode, 1)
        self.assertEqual(json.loads(p.stdout), {"driver": None, "from": "environment", "value": "gpt",
                                               "problem": "HARNESS_DRIVER='gpt' is not one of claude, codex"})
        self.assertOneLineError(self.work("dispatch", env=env), "HARNESS_DRIVER='gpt'")
        self.project_settings({"HARNESS_DRIVER": False})
        self.assertOneLineError(self.work("dispatch"), "HARNESS_DRIVER")
        self.assertEqual(self.gh_calls(), [])
        self.assertEqual(self.claude_calls(), [])

    def test_codex_dispatch_launches_nothing(self):
        self.write_run(19, venue="bg", bg_id="prior")
        before = self.run_records()
        self.scenario(issues=[issue()], ready=[ready_row(12)])
        for flags in ((), ("--only", "12"), ("--after", "11"), ("--dry-run",)):
            self.assertOneLineError(self.work("dispatch", *flags, env=self.env(HARNESS_DRIVER="codex")),
                                    "Codex launcher", "nothing started")
        self.assertEqual(self.run_records(), before)
        self.assertEqual(self.gh_calls(), [])
        self.assertEqual(self.claude_calls(), [])

    def test_claude_dispatch_unchanged(self):
        results = []
        for extra in ({}, {"HARNESS_DRIVER": "claude"}):
            self.scenario(issues=[issue()], ready=[ready_row(12)])
            p = self.ok("dispatch", env=self.env(**extra))
            [record] = self.run_records()
            self.assertNotIn("driver", record)
            results.append((p.stdout, p.stderr, self.claude_calls()[0]["argv"]))
            if not extra:
                self.setUp()
        self.assertEqual(results[0], results[1])

    def test_codex_refusal_for_sensitive_projects(self):
        with patch.object(sys, "path", [os.path.join(os.path.dirname(HERE), "lib"), *sys.path]):
            from harness_lib.drivers import codex_refusal
        for key in ("HARNESS_SENSITIVE_PATHS", "HARNESS_GPT_OMIT_PRIVATE"):
            for project, env, refused in (
                ({}, {}, False), ({key: "1"}, {}, True), ({}, {key: "1"}, True),
                ({key: "1"}, {"HARNESS_CODEX_DATA": "allow"}, False),
                ({"HARNESS_CODEX_DATA": "allow"}, {key: "1"}, False),
                ({key: "1", "HARNESS_CODEX_DATA": "allow"}, {"HARNESS_CODEX_DATA": "deny"}, True),
            ):
                with self.subTest(key=key, project=project, env=env), patch.dict(os.environ, self.env(**env), clear=True):
                    self.project_settings(project)
                    reason = codex_refusal(self.repo)
                    if refused:
                        self.assertIn(key, reason)
                    else:
                        self.assertIsNone(reason)


class AllProjects(ProjectsTest):
    def test_all_projects_skips_codex_project(self):
        self.register("alpha-app", "beta-app")
        self.commit_settings("alpha-app", {AUTODISPATCH: "1", "HARNESS_DRIVER": "codex"})
        self.board("alpha-app", ready=(21,))
        self.board("beta-app", ready=(31,))
        p = self.work("dispatch", "--all-projects", cwd=self.elsewhere)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("skip alpha-app: driver codex", p.stdout.splitlines())
        self.assertEqual(self.launches(), [("beta-app", 31)])
        self.assertEqual(self.started_in("alpha-app"), [])

    def test_invalid_project_reports_failure_and_continues(self):
        self.register("alpha-app", "beta-app")
        self.commit_settings("alpha-app", {AUTODISPATCH: "1", "HARNESS_DRIVER": "gpt"})
        self.board("beta-app", ready=(31,))
        p = self.work("dispatch", "--all-projects", "--json", cwd=self.elsewhere)
        self.assertOneLineError(p, "alpha-app", "HARNESS_DRIVER='gpt'")
        alpha, beta = json.loads(p.stdout)["projects"]
        self.assertEqual((alpha["status"], beta["status"]), ("failed", "dispatched"))
        self.assertEqual(self.launches(), [("beta-app", 31)])
