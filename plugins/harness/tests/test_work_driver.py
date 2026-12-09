"""Driver selection, dispatch admission and the project data policy (#555)."""
from __future__ import annotations

import json
import os
import sys
from unittest.mock import patch

import work_support
from work_support import (
    AUTODISPATCH,
    BINS,
    HERE,
    CopiedProject,
    ProjectsTest,
    RowsInProcess,
    WorkTest,
    executable,
    issue,
    parsed_argv,
    ready_row,
    tearDownModule,
    write,
)

__all__ = ["setUpModule", "tearDownModule"]

# One stand-in for the three provider CLIs (#652): each answers only its read-only status probe, logged in unless its
# name is in FAKE_PROVIDERS_OUT (claude, codex, agy); any other invocation, a prompt or a session, goes to
# FAKE_PROVIDER_LOG and fails.
PROVIDER_FAKE = """
import json, os, sys
name, args = os.path.basename(sys.argv[0]), sys.argv[1:]
out = name in os.environ.get("FAKE_PROVIDERS_OUT", "").split(",")
probe = {"claude": ["auth", "status", "--json"], "codex": ["login", "status"], "agy": ["usage", "--json"]}[name]
if args == probe:
    if name == "claude":
        print(json.dumps({"loggedIn": not out, "authMethod": "claude.ai"}))
    elif name == "codex":
        print("Not logged in" if out else "Logged in using ChatGPT", file=sys.stderr)
        sys.exit(1 if out else 0)
    elif out:
        print('AGY_ERROR: {"status":"UNAUTHENTICATED","short_error":"Sign in"}', file=sys.stderr)
        sys.exit(1)
    else:
        print(json.dumps({"command": {"data": {"groups": []}}}))
    sys.exit(0)
if args != ["--version"] and os.environ.get("FAKE_PROVIDER_LOG"):
    with open(os.environ["FAKE_PROVIDER_LOG"], "a") as log:
        print(json.dumps([name, args]), file=log)
sys.exit(1)
"""
PROVIDER_BINS = {}
SENSITIVE = {"HARNESS_SENSITIVE_PATHS": "private/**"}


def setUpModule():
    work_support.setUpModule()
    folder = os.path.join(BINS["root"], "providers")
    for name in ("claude", "codex", "agy"):
        PROVIDER_BINS[name] = executable(os.path.join(folder, name), f"#!{sys.executable} -IS\n" + PROVIDER_FAKE)

def settings(root, values, name="settings.json"):
    write(os.path.join(root, ".claude", name), json.dumps({"env": values}))


class Driver(RowsInProcess, CopiedProject, WorkTest):
    def project_settings(self, values):
        settings(self.repo, values)
        self.git(self.repo, "add", ".claude/settings.json")
        self.git(self.repo, "commit", "--allow-empty", "-qm", "Project settings")

    def provider_env(self, out=(), **extra):
        """The environment with every provider CLI the stand-in, logged in but for those named in `out`."""
        return self.env(HARNESS_CLAUDE=PROVIDER_BINS["claude"], HARNESS_CODEX=PROVIDER_BINS["codex"],
                        HARNESS_AGY=PROVIDER_BINS["agy"], FAKE_PROVIDERS_OUT=",".join(out),
                        FAKE_PROVIDER_LOG=os.path.join(self.tmp, "providers.log"), **extra)

    def preview(self, stage, out=(), **env):
        """(exit code, JSON) of `driver --stage STAGE --json` (#652)."""
        p = self.work("driver", "--stage", stage, "--json", env=self.provider_env(out, **env))
        self.assertTrue(p.stdout.strip(), f"exit {p.returncode}: {p.stderr}")
        return p.returncode, json.loads(p.stdout)

    def assertNothingLaunched(self):
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "providers.log")), "a provider got a prompt")
        self.assertEqual(self.claude_calls(), [])
        self.assertEqual(self.run_records(), [])
        self.assertEqual(self.gh_calls(), [])

    def test_default_is_claude(self):
        self.assertEqual(self.ok_json("driver", "--json"),
                         {"driver": "claude", "from": "default", "value": None, "problem": None})

    def test_active_cli_session_auto_detect_and_override_precedence(self):
        # Codex session marker auto-selects codex as host and default builder when HARNESS_DRIVER is unset.
        codex_only = self.ok_json("driver", "--json", env=self.env(CODEX_THREAD_ID="thread-754"))
        self.assertEqual(codex_only, {"driver": "codex", "from": "session", "value": "codex", "problem": None})
        code, preview = self.preview("code", CODEX_THREAD_ID="thread-754")
        self.assertEqual((code, preview["host"], preview["builder"], preview["source"]["host"]),
                         (0, "codex", "codex", "session"))

        # Claude session marker auto-selects claude from session.
        claude_only = self.ok_json("driver", "--json", env=self.env(CLAUDE_CODE_SESSION_ID="sess-754"))
        self.assertEqual(claude_only, {"driver": "claude", "from": "session", "value": "claude", "problem": None})

        # Explicit HARNESS_ACTIVE_CLI overrides native markers, and explicit HARNESS_DRIVER overrides both.
        active = self.ok_json(
            "driver", "--json",
            env=self.env(CLAUDE_CODE_SESSION_ID="sess-754", HARNESS_ACTIVE_CLI="codex"),
        )
        self.assertEqual(active, {"driver": "codex", "from": "session", "value": "codex", "problem": None})

        explicit = self.ok_json(
            "driver", "--json",
            env=self.env(CODEX_THREAD_ID="thread-754", HARNESS_DRIVER="claude"),
        )
        self.assertEqual(explicit, {"driver": "claude", "from": "environment", "value": "claude", "problem": None})

        # Machine/project HARNESS_DRIVER beats session auto-detection.
        self.project_settings({"HARNESS_DRIVER": "claude"})
        proj = self.ok_json("driver", "--json", env=self.env(CODEX_THREAD_ID="thread-754"))
        self.assertEqual(proj, {"driver": "claude", "from": "project", "value": "claude", "problem": None})

        # active_cli recognizes Antigravity markers as "gemini", and resolve_driver selects gemini from session when unset.
        with patch.object(sys, "path", [os.path.join(os.path.dirname(HERE), "lib"), *sys.path]):
            from harness_lib.drivers import active_cli, resolve_driver
        with patch.dict(os.environ, self.env(ANTIGRAVITY_AGENT="1"), clear=True):
            self.assertEqual(active_cli(), "gemini")
            self.assertEqual(resolve_driver(self.repo)["driver"], "claude")  # project HARNESS_DRIVER=claude still wins
        self.project_settings({})
        with patch.dict(os.environ, self.env(ANTIGRAVITY_AGENT="1"), clear=True):
            self.assertEqual(resolve_driver(self.repo),
                             {"driver": "gemini", "from": "session", "value": "gemini", "problem": None})
        with patch.dict(os.environ, self.env(CODEX_THREAD_ID="t-1", HARNESS_DRIVER_FROM="fallback"), clear=True):
            self.assertEqual(resolve_driver(self.repo, owner=True)["driver"], "claude")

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
                                               "problem": "HARNESS_DRIVER='gpt' is not one of claude, codex, gemini"})
        self.assertOneLineError(self.work("dispatch", env=env), "HARNESS_DRIVER='gpt'")
        self.project_settings({"HARNESS_DRIVER": False})
        self.assertOneLineError(self.work("dispatch"), "HARNESS_DRIVER")
        self.assertEqual(self.gh_calls(), [])
        self.assertEqual(self.claude_calls(), [])

    def test_claude_dispatch_unchanged(self):
        results = []
        for extra in ({}, {"HARNESS_DRIVER": "claude"}):
            self.scenario(issues=[issue()], ready=[ready_row(12)])
            p = self.ok("dispatch", env=self.env(**extra))
            [record] = self.run_records()
            self.assertNotIn("driver", record)
            # #603: --mcp-config=<runs dir>/<run id>.mcp.json differs per run; compare what its file holds
            results.append((p.stdout, p.stderr, parsed_argv(self.claude_calls()[0]["argv"])))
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


    # ------------------------------------------------------- stage previews: host, builder and reviewer (#652)
    def test_unset_stage_preview_keeps_current_drivers(self):
        for env, family, host_source in (({}, "claude", "default"),
                                         ({"HARNESS_DRIVER": "codex"}, "codex", "environment")):
            with self.subTest(env=env):
                code, data = self.preview("review", **env)
                self.assertEqual(code, 0, data)
                self.assertEqual((data["host"], data["builder"], data["reviewer"]), (family, family, family))
                self.assertEqual((data["source"]["host"], data["source"]["reviewer"]), (host_source, "default"))
                self.assertIs(data["independent_required"], False)
                self.assertIs(data["satisfied"], True)
                self.assertEqual((data["skipped"], data["problem"]), ([], None))
                code, data = self.preview("code", **env)
                self.assertEqual((code, data["host"], data["builder"]), (0, family, family))
        self.assertNothingLaunched()

    def test_builder_override_keeps_claude_host(self):
        for env, host, builder, host_source in (
            ({"HARNESS_BUILD_DRIVER": "codex"}, "claude", "codex", "default"),
            ({"HARNESS_BUILD_DRIVER": " Gemini "}, "claude", "gemini", "default"),
            ({"HARNESS_DRIVER": "codex", "HARNESS_BUILD_DRIVER": "claude"}, "codex", "claude", "environment"),
        ):
            with self.subTest(env=env):
                code, data = self.preview("code", **env)
                self.assertEqual(code, 0, data)
                self.assertEqual((data["host"], data["builder"]), (host, builder))
                self.assertEqual((data["source"]["host"], data["source"]["builder"]), (host_source, "environment"))
                self.assertIsNone(data["problem"])
        # the no-stage command keeps its contract: the host alone, which a builder or reviewer setting never changes
        overrides = {"HARNESS_BUILD_DRIVER": "codex", "HARNESS_REVIEW_DRIVER": "auto"}
        self.assertEqual(self.ok_json("driver", "--json", env=self.provider_env(**overrides)),
                         {"driver": "claude", "from": "default", "value": None, "problem": None})
        self.assertNothingLaunched()
        # and dispatch still launches the Claude host session, no Codex orchestrator
        self.scenario(issues=[issue()], ready=[ready_row(12)])
        self.ok("dispatch", env=self.env(**overrides))
        [record] = self.run_records()
        self.assertNotIn("driver", record)
        self.assertIn("/harness:work 12", [call["argv"][-1] for call in self.claude_calls()])

    def test_independent_reviewer_priority_uses_permitted_families(self):
        auto = {"HARNESS_REVIEW_DRIVER": "auto"}
        # (row, environment, logged out, project settings, builder, reviewer, skipped in order, a needle per reason)
        for row, env, out, project, builder, reviewer, skipped, needles in (
            ("claude builder", {}, (), {}, "claude", "codex", [], {}),
            ("claude builder, codex logged out", {}, ("codex",), {}, "claude", None, ["codex", "gemini"],
             {"gemini": "unverified"}),
            ("codex host", {"HARNESS_DRIVER": "codex"}, (), {}, "codex", "claude", [], {}),
            ("codex builder, claude logged out", {"HARNESS_BUILD_DRIVER": "codex"}, ("claude",), {}, "codex", None,
             ["claude", "gemini"], {"gemini": "unverified"}),
            ("gemini builder", {"HARNESS_BUILD_DRIVER": "gemini"}, (), {}, "gemini", "claude", [], {}),
            ("gemini builder, claude logged out", {"HARNESS_BUILD_DRIVER": "gemini"}, ("claude",), {}, "gemini",
             "codex", ["claude"], {}),
            ("claude builder, codex not permitted", {}, (), SENSITIVE, "claude", None, ["codex", "gemini"],
             {"codex": "HARNESS_CODEX_DATA"}),
        ):
            with self.subTest(row=row):
                if project:
                    self.project_settings(project)
                code, data = self.preview("review", out, **auto, **env)
                self.assertEqual(code, 0 if reviewer else 1, data)
                host = "codex" if env.get("HARNESS_DRIVER") == "codex" else "claude"
                self.assertEqual((data["host"], data["builder"], data["reviewer"]), (host, builder, reviewer))
                self.assertIs(data["independent_required"], True)
                self.assertIs(data["satisfied"], reviewer is not None)
                self.assertEqual(data["source"]["reviewer"], "environment")
                self.assertEqual([s["provider"] for s in data["skipped"]], skipped)
                for s in data["skipped"]:
                    self.assertTrue(isinstance(s["reason"], str) and s["reason"].strip(), s)
                    if s["provider"] in needles:
                        self.assertIn(needles[s["provider"]], s["reason"])
                if reviewer:
                    self.assertIsNone(data["problem"])
                else:
                    self.assertTrue(data["problem"], data)
        self.assertNothingLaunched()

    def test_explicit_unavailable_or_same_family_review_has_no_fallback(self):
        for row, env, out in (
            ("same family", {"HARNESS_REVIEW_DRIVER": "claude"}, ()),
            ("same family, builder inherited from the codex host",
             {"HARNESS_DRIVER": "codex", "HARNESS_REVIEW_DRIVER": " Codex "}, ()),
            ("unavailable", {"HARNESS_REVIEW_DRIVER": "codex"}, ("codex",)),
            ("unverified", {"HARNESS_BUILD_DRIVER": "codex", "HARNESS_REVIEW_DRIVER": "gemini"}, ()),
        ):
            with self.subTest(row=row):
                code, data = self.preview("review", out, **env)
                self.assertEqual(code, 1, data)
                self.assertIsNone(data["reviewer"])
                self.assertIs(data["satisfied"], False)
                self.assertIs(data["independent_required"], True)
                self.assertTrue(data["problem"], data)
        with self.subTest(row="control: an available independent reviewer"):
            code, data = self.preview("review", HARNESS_BUILD_DRIVER="codex", HARNESS_REVIEW_DRIVER="claude")
            self.assertEqual((code, data["builder"], data["reviewer"], data["satisfied"]), (0, "codex", "claude", True))
        self.assertNothingLaunched()

    def test_invalid_stage_setting_fails_and_blank_falls_through(self):
        for name in ("HARNESS_BUILD_DRIVER", "HARNESS_REVIEW_DRIVER"):
            with self.subTest(name=name):
                code, data = self.preview("review", **{name: "gpt"})
                self.assertEqual(code, 1, data)
                self.assertIn(f"{name}='gpt'", data["problem"])
                p = self.work("driver", "--stage", "review", env=self.provider_env(**{name: "gpt"}))
                self.assertOneLineError(p, f"{name}='gpt'")
        # a blank setting does not select: the project's builder and the machine's reviewer apply
        self.project_settings({"HARNESS_BUILD_DRIVER": "Codex"})
        settings(self.home, {"HARNESS_REVIEW_DRIVER": "auto"})
        code, data = self.preview("review", HARNESS_BUILD_DRIVER="  ", HARNESS_REVIEW_DRIVER=" ")
        self.assertEqual(code, 0, data)
        self.assertEqual((data["host"], data["builder"], data["reviewer"]), ("claude", "codex", "claude"))
        self.assertEqual((data["source"]["builder"], data["source"]["reviewer"]), ("project", "machine"))
        self.assertIs(data["independent_required"], True)
        self.assertNothingLaunched()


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
