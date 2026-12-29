"""harness-work dispatch: the argv of a Claude launch (#603). Every bg and headless launch names the ticket's code route
tier as `--model`, and closes the session's MCP servers to the ones HARNESS_DISPATCH_MCP keeps (`--strict-mcp-config`
and one `--mcp-config=<path>` token naming `<runs dir>/<run id>.mcp.json`, mode 0600, so no server definition and none
of its secrets is on the command line), a bg one with Chrome and the easel plugin off unless kept by name; an ops
ticket keeps the account's connectors. The fixtures, and the expected argv shapes (bg_launch, headless_launch,
parsed_argv), are in work_support.py.

Run: python3 -m unittest discover -s plugins/harness/tests -p "test_work_dispatch_launch.py" -v
"""

from __future__ import annotations

import unittest

from work_support import *  # noqa: F401,F403

NAME = "proj #12 Add the board tool"
PROMPT = "/harness:work 12"
OPS_TITLE = "Fill in the blank regions"
OPS_LABELS = ("ops", "status:ready", "size:M", "risk:low", "needs-local")


def stdio(tag):
    """A stdio server definition told apart by `tag`, so one taken from the wrong source fails the comparison."""
    return {"type": "stdio", "command": f"/opt/{tag}/bin/server", "args": ["--tag", tag], "env": {"TAG": tag}}


def http(tag):
    return {"type": "http", "url": f"https://{tag}.example.test/mcp", "headers": {"X-Tag": tag}}


def labels(kind, size, risk):
    return (kind, "status:ready", "size:" + size, "risk:" + risk)


class DispatchLaunch(RowsInProcess, CopiedProject, WorkTest):
    def configure(self, **env):
        """The main checkout's .claude/settings.json with these env keys."""
        write(os.path.join(self.repo, ".claude", "settings.json"), json.dumps({"env": env}))

    def claude_config(self, local=None, user=None, other=None, folder=None):
        """The Claude config file, ~/.claude.json (or <folder>/.claude.json): `user` as its top-level mcpServers,
        `local` as the main checkout's projects entry's, `other` as another project's."""
        data = {"numStartups": 7, "projects": {}}
        if user is not None:
            data["mcpServers"] = user
        if local is not None:
            data["projects"][os.path.realpath(self.repo)] = {"allowedTools": [], "mcpServers": local}
        if other is not None:
            data["projects"][os.path.join(self.tmp, "elsewhere")] = {"allowedTools": [], "mcpServers": other}
        write(os.path.join(folder or self.home, ".claude.json"), json.dumps(data))

    def project_mcp(self, servers):
        """<main checkout>/.mcp.json."""
        write(os.path.join(self.repo, ".mcp.json"), json.dumps({"mcpServers": servers}))

    def warnings(self, p):
        return [ln for ln in p.stderr.splitlines() if ln.startswith("harness-work:")]

    def bg_dispatch(self, *flags, env=None):
        """One bg dispatch of #12 (size:S risk:low task) under `env` extras: its result and its one claude call."""
        self.scenario(issues=[issue()], ready=[ready_row(12)])
        p = self.ok("dispatch", *flags, env=self.env(**(env or {})))
        [call] = self.claude_calls()
        return p, call

    def headless_call(self):
        self.assertTrue(wait_for(lambda: len(self.claude_calls()) == 1), self.claude_calls())
        [record] = self.run_records()
        self.assertTrue(wait_for(lambda: pid_gone(record["pid"])))
        return self.claude_calls()[0]

    # ---- the model: the code route's tier on every launch
    def test_every_launch_names_its_code_routes_tier_as_the_model(self):
        # One bg dispatch of four tickets: sonnet only for a size:S risk:low non-bug, opus otherwise, the route's
        # effort beside it, and the model in each run record.
        rows = [(12, "Small task", labels("task", "S", "low"), "sonnet", "high"),
                (13, "Medium task", labels("task", "M", "low"), "opus", "high"),
                (14, "Risky task", labels("task", "S", "high"), "opus", "xhigh"),
                (15, "Small bug", labels("bug", "S", "low"), "opus", "high")]
        self.scenario(issues=[issue(n, labels=lab, title=t) for n, t, lab, _, _ in rows],
                      ready=[ready_row(n, t, labels=lab) for n, t, lab, _, _ in rows])
        p = self.ok("dispatch", "--max", "4")
        self.assertEqual(self.warnings(p), [], p.stderr)
        calls = {c["argv"][-1]: parsed_argv(c["argv"]) for c in self.claude_calls()}
        records = {r["ticket"]: r for r in self.run_records()}
        for n, title, _, model, effort in rows:
            with self.subTest(ticket=n, model=model):
                self.assertEqual(calls.get(f"/harness:work {n}"),
                                 bg_launch(f"proj #{n} {title}", f"/harness:work {n}", model, effort))
                self.assertEqual(records[n].get("model"), model)

        # HARNESS_CODE_TIER replaces the labels' tier (and their effort), from settings.json or the environment
        for label, ticket_labels, setting, model in (
                ("settings.json opus on a size:S risk:low task", labels("task", "S", "low"), "file", "opus"),
                ("environment sonnet on a size:M risk:high task", labels("task", "M", "high"), "env", "sonnet")):
            with self.subTest(label):
                self.setUp()
                env = self.env()
                if setting == "file":
                    self.configure(HARNESS_CODE_TIER=model)
                else:
                    env = self.env(HARNESS_CODE_TIER=model)
                self.scenario(issues=[issue(labels=ticket_labels)], ready=[ready_row(12, labels=ticket_labels)])
                self.ok("dispatch", env=env)
                [call] = self.claude_calls()
                self.assertEqual(parsed_argv(call["argv"]), bg_launch(NAME, PROMPT, model))
                self.assertEqual(self.run_records()[0].get("model"), model)

        with self.subTest("headless: size:S risk:high is opus at xhigh"):
            self.setUp()
            risky = labels("task", "S", "high")
            self.scenario(issues=[issue(labels=risky)], ready=[ready_row(12, labels=risky)])
            self.ok("dispatch", "--venue", "headless")
            call = self.headless_call()
            self.assertEqual(parsed_argv(call["argv"]), headless_launch(PROMPT, DEFAULT_KEY_CMD, "opus", "xhigh"))
            self.assertEqual(self.run_records()[0].get("model"), "opus")

    # ---- the exact argv of each venue
    def test_bg_argv_closes_mcp_chrome_and_easel(self):
        # Servers in all three sources, and HARNESS_DISPATCH_MCP unset: the session keeps none of them.
        self.claude_config(local={"loc": stdio("loc")}, user={"usr": http("usr")})
        self.project_mcp({"prj": stdio("prj")})
        p, call = self.bg_dispatch()
        self.assertEqual(self.warnings(p), [], p.stderr)
        self.assertIn(f"#12 bg on {BRANCH} (id abc123)", p.stdout)
        self.assertEqual(parsed_argv(call["argv"]), bg_launch(NAME, PROMPT, "sonnet"))
        self.assertEqual(call["argv"][-1], PROMPT)          # the variadic --mcp-config never takes the prompt
        self.assertEqual(os.path.realpath(call["cwd"]), self.worktree_path())
        [record] = self.run_records()
        self.assertEqual((record["venue"], record["bg_id"], record.get("model")), ("bg", "abc123", "sonnet"))

    def test_headless_argv_keeps_the_key_helper_and_adds_model_and_mcp(self):
        keyfile = write(os.path.join(self.tmp, "key.txt"), SECRET + "\n")
        key_cmd = f"cat {keyfile}"
        self.claude_config(user={"usr": http("usr"), "spare": stdio("spare")})
        self.scenario(issues=[issue()], ready=[ready_row(12)])
        p = self.ok("dispatch", "--venue", "headless",
                    env=self.env(HARNESS_API_KEY_CMD=key_cmd, HARNESS_DISPATCH_MCP="usr"))
        self.assertEqual(self.warnings(p), [], p.stderr)
        call = self.headless_call()
        self.assertEqual(parsed_argv(call["argv"]),
                         headless_launch(PROMPT, key_cmd, "sonnet", mcp={"usr": http("usr")}))
        self.assertNotIn(SECRET, json.dumps(call))
        [record] = self.run_records()
        self.assertEqual((record["venue"], record.get("model")), ("headless", "sonnet"))

    def test_kept_servers_secrets_stay_off_the_command_line(self):
        # Review of #603: a kept server's env secret and an http server's header token go to the run's own
        # <id>.mcp.json (mode 0600, written before the session starts), never into the claude argv, on both venues.
        env_secret, header_token = "envsecret-5c1e9a7d", "hdrtoken-8b2f6e03"
        kept = {"vault": {"type": "stdio", "command": "/opt/vault/bin/server", "args": ["--quiet"],
                          "env": {"VAULT_TOKEN": env_secret}},
                "api": {"type": "http", "url": "https://api.example.test/mcp",
                        "headers": {"Authorization": "Bearer " + header_token}}}
        for venue in ("bg", "headless"):
            with self.subTest(venue=venue):
                self.setUp()
                self.claude_config(user=dict(kept, spare=stdio("spare")))
                self.scenario(issues=[issue()], ready=[ready_row(12)])
                p = self.ok("dispatch", "--venue", venue, env=self.env(HARNESS_DISPATCH_MCP="vault,api"))
                self.assertEqual(self.warnings(p), [], p.stderr)
                if venue == "bg":
                    [call] = self.claude_calls()
                    expected = bg_launch(NAME, PROMPT, "sonnet", mcp=kept)
                else:
                    call = self.headless_call()
                    expected = headless_launch(PROMPT, DEFAULT_KEY_CMD, "sonnet", mcp=kept)
                for secret in (env_secret, header_token):
                    self.assertFalse([a for a in call["argv"] if secret in a], call["argv"])
                self.assertEqual(parsed_argv(call["argv"]), expected)
                [record] = self.run_records()
                [path] = [a[len("--mcp-config="):] for a in call["argv"] if a.startswith("--mcp-config=")]
                self.assertEqual(os.path.realpath(path),
                                 os.path.realpath(os.path.join(self.runs_dir(), record["id"] + ".mcp.json")))
                self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
                self.assertEqual(json.loads(call.get("mcp_config") or "null"), {"mcpServers": kept})
                self.assertEqual(self.read_json(path), {"mcpServers": kept})
                self.assertEqual([r["ticket"] for r in self.ok_json("runs", "--json")], [12])

    # ---- HARNESS_DISPATCH_MCP: which servers a session keeps, and where their definitions come from
    def test_kept_servers_come_from_local_then_project_then_user(self):
        # (label, ~/.claude.json, .mcp.json, CLAUDE_CONFIG_DIR's own config file, HARNESS_DISPATCH_MCP, kept)
        rows = [
            ("a name in all three: the local one",
             dict(local={"shared": stdio("local-shared"), "loc": stdio("loc")},
                  user={"shared": http("user-shared"), "prj": http("user-prj"), "usr": http("usr"),
                        "spare": stdio("spare")}),
             {"shared": stdio("project-shared"), "prj": http("prj")}, None, "shared,prj,usr",
             {"shared": stdio("local-shared"), "prj": http("prj"), "usr": http("usr")}),
            ("no local entry, another project's ignored: the project one; names padded",
             dict(other={"shared": stdio("elsewhere-shared")},
                  user={"shared": http("user-shared"), "usr": http("usr")}),
             {"shared": stdio("project-shared")}, None, " usr , shared ",
             {"usr": http("usr"), "shared": stdio("project-shared")}),
            ("user only", dict(user={"usr": http("usr"), "spare": stdio("spare")}), None, None, "usr",
             {"usr": http("usr")}),
            ("CLAUDE_CONFIG_DIR's config file, not ~/.claude.json", dict(user={"usr": http("home-usr")}), None,
             dict(user={"usr": http("dir-usr")}), "usr", {"usr": http("dir-usr")}),
        ]
        for label, config, project, config_dir, named, kept in rows:
            with self.subTest(label):
                self.setUp()
                self.claude_config(**config)
                if project is not None:
                    self.project_mcp(project)
                extra = {}
                if config_dir is not None:
                    folder = self.mk("config-dir")
                    self.claude_config(folder=folder, **config_dir)
                    extra["CLAUDE_CONFIG_DIR"] = folder
                p, call = self.bg_dispatch(env=dict(extra, HARNESS_DISPATCH_MCP=named))
                self.assertEqual(self.warnings(p), [], p.stderr)
                self.assertEqual(parsed_argv(call["argv"]), bg_launch(NAME, PROMPT, "sonnet", mcp=kept))

    def test_the_server_list_is_read_like_the_routing_settings(self):
        # The environment when not blank, else `env` in the main checkout's .claude/settings.json.
        servers = {"usr": http("usr"), "prj": stdio("prj"), "spare": stdio("spare")}
        for label, in_file, in_env, kept in (("settings.json only", "usr", None, ["usr"]),
                                             ("the environment over settings.json", "usr", "prj", ["prj"]),
                                             ("a blank environment falls back", "prj,usr", "  ", ["prj", "usr"])):
            with self.subTest(label):
                self.setUp()
                self.claude_config(user=servers)
                self.configure(HARNESS_DISPATCH_MCP=in_file)
                p, call = self.bg_dispatch(env={} if in_env is None else {"HARNESS_DISPATCH_MCP": in_env})
                self.assertEqual(self.warnings(p), [], p.stderr)
                self.assertEqual(parsed_argv(call["argv"]),
                                 bg_launch(NAME, PROMPT, "sonnet", mcp={n: servers[n] for n in kept}))

    def test_a_name_found_nowhere_is_one_warning_and_every_launch_goes_ahead(self):
        # No Claude config file at all; .mcp.json defines prj. Two launches, one warning naming the missing server.
        self.project_mcp({"prj": stdio("prj")})
        self.scenario(issues=[issue(12), issue(13, title="Second")], ready=[ready_row(12), ready_row(13, "Second")])
        p = self.ok("dispatch", "--max", "2", env=self.env(HARNESS_DISPATCH_MCP="prj,ghost-server"))
        self.assertIn("#12 bg on", p.stdout)
        self.assertIn("#13 bg on", p.stdout)
        warned = self.warnings(p)
        self.assertEqual(len(warned), 1, p.stderr)
        self.assertIn("ghost-server", warned[0])
        self.assertEqual(p.stderr.count("ghost-server"), 1, p.stderr)
        calls = {c["argv"][-1]: parsed_argv(c["argv"]) for c in self.claude_calls()}
        self.assertEqual(calls, {
            PROMPT: bg_launch(NAME, PROMPT, "sonnet", mcp={"prj": stdio("prj")}),
            "/harness:work 13": bg_launch("proj #13 Second", "/harness:work 13", "sonnet", mcp={"prj": stdio("prj")})})

    def test_chrome_and_easel_are_kept_by_name(self):
        # Neither special name is looked up or warned about; each keeps its own part of the session.
        for named, chrome, easel, kept in (("claude-in-chrome", True, False, {}),
                                           ("easel", False, True, {}),
                                           ("usr, easel,claude-in-chrome", True, True, {"usr": http("usr")})):
            with self.subTest(named=named):
                self.setUp()
                self.claude_config(user={"usr": http("usr")})
                p, call = self.bg_dispatch(env={"HARNESS_DISPATCH_MCP": named})
                self.assertEqual(self.warnings(p), [], p.stderr)
                self.assertEqual(parsed_argv(call["argv"]),
                                 bg_launch(NAME, PROMPT, "sonnet", mcp=kept, chrome=chrome, easel=easel))

    # ---- an ops ticket needs the account's connectors
    def test_an_ops_ticket_gets_the_model_and_keeps_its_connectors(self):
        self.claude_config(user={"usr": http("usr")})
        self.scenario(issues=[issue(12, labels=OPS_LABELS, title=OPS_TITLE)],
                      ready=[ready_row(12, OPS_TITLE, labels=OPS_LABELS)])
        self.ok("dispatch", env=self.env(HARNESS_DISPATCH_MCP="usr"))
        [call] = self.claude_calls()
        self.assertEqual(call["argv"], ["--bg", "-n", f"proj #12 {OPS_TITLE}", "--permission-mode", "auto",
                                        "--model", "opus", "--effort", "high", PROMPT])
        self.assertEqual(os.path.realpath(call["cwd"]), os.path.realpath(self.repo))
        self.assertEqual(self.run_records()[0].get("model"), "opus")


if __name__ == "__main__":
    unittest.main()
