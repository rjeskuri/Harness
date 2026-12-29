"""Native Claude bundle roles through harness-work role start, wait and stop (#655), and role verify-claude (#737)."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

from work_roles_support import CREDS, PLUGIN, RoleFixture
from work_support import RowsInProcess, executable, setUpModule, tearDownModule, wait_for, write

QUESTION = "Quel résultat synthétique a été approuvé ?"
SOURCE = "answer = 'approved source marker'"
EVIDENCE = "Board capture with the approved evidence marker."
PRIVATE = "Unselected checkout content marker."
AMBIENT = "Synthetic ambient configuration marker."
REVIEW = "[]\n\nVERDICT: reviewed."
ADVICE = "The approved answer comes from answer.py and the board capture."
MODEL = "claude-opus-5-5"
SESSION = "550e8400-e29b-41d4-a716-446655440655"
API_ENV = (*CREDS, "AWS_SESSION_TOKEN", "GOOGLE_APPLICATION_CREDENTIALS", "FIXTURE_API_TOKEN")
STOCK_AGENTS = ("claude", "Explore", "general-purpose", "Plan")
STOCK_PLUGINS = ("cc-plugin-agents-md@builtin", "cc-plugin-privacy@builtin",
                 "cc-plugin-plugin-authoring@builtin", "cc-plugin-verbs@builtin",
                 "cc-plugin-flag-gate@builtin", "cc-plugin-flag@builtin")
VERSION = "2.1.339"                 # the Claude Code release verified live for #733
UPDATE = "2.1.340"                  # an auto-update past the shipped pin, admitted only by a passing check (#737)
CALLER_USER = "role-fixture-user"   # the caller's USER, which the macOS CLI needs to find its keychain login
# The print process's initialize account as 2.1.339 reports a subscription login: the plan's display name, no
# tokenSource and no apiKeySource (while `auth status` reports the class, "max").
ACCOUNT = {"email": "fixture@example.invalid", "organization": "Fixture Organization",
           "subscriptionType": "Claude Ultra", "apiProvider": "firstParty"}

# This executable only implements subscription status and print mode. It neither opens a connection nor
# executes a tool, hook or MCP server. Its receipts capture the actual child process boundary. It imitates the
# observed 2.1.339 (#733): the subscription login is visible only with USER in its environment, the initialize
# account names the plan, and the query turn re-emits the init (fresh uuid and written_at) before thinking events,
# a thinking-only assistant message, the text message and a rate-limit event.
CLAUDE = r'''
import fcntl, json, os, signal, sys
from pathlib import Path

root = Path(__file__).resolve().parent
fixture = json.loads((root / "native.json").read_text())
args = sys.argv[1:]
unsafe = fixture["unsafe"]
session = fixture["session_id"]
version = fixture["version"]
login = "USER" in os.environ    # without USER the macOS CLI cannot find its keychain login
cwd = str(Path.cwd())
tools = {"tools": ["Read", "Bash"], "agent-tool": ["Agent"], "task-tool": ["Task"]}.get(unsafe, [])
private_servers = [{"name": "fixture-private", "status": "connected", "source": "user"}]
servers = private_servers if unsafe == "mcp" else []
settings = {"apiKeyHelper": "/never/run/fixture-key-helper"} if unsafe == "settings" else {}


def option(flag):
    for index, arg in enumerate(args):
        if arg.startswith(flag + "="):
            return arg.split("=", 1)[1]
        if arg == flag and index + 1 < len(args):
            return args[index + 1]


def config(flag):
    value = option(flag)
    if value is None:
        return {}
    if value.startswith("{"):
        return json.loads(value)
    path = Path(value).resolve()
    return json.loads(path.read_bytes()) if path.is_relative_to(root) and path.is_file() else value


def record(stdin, **extra):
    with (root / "native.calls").open("a", encoding="utf-8") as out:
        print(json.dumps(dict(pid=os.getpid(), args=args, stdin=stdin, cwd=cwd, env=dict(os.environ), **extra),
                         ensure_ascii=False), file=out)


def emit(event):
    print(json.dumps(event), flush=True)


if args == ["--version"]:
    record("")
    print(f"{version} (Claude Code)")
    sys.exit(0)
if args[:2] == ["auth", "status"]:
    record("")
    account = {"loggedIn": True, "authMethod": "claude.ai" if login else "oauth_token", "apiProvider": "firstParty",
               "apiKeySource": None}
    if login and unsafe != "subscription-status":
        account["subscriptionType"] = "max"
    emit(account)
    sys.exit(0)
if not ({"-p", "--print"} & set(args)) or option("--output-format") != "stream-json":
    record("")
    sys.exit("expected native print with stream-json output")

cli_config = {"settings": config("--settings"), "mcp_config": config("--mcp-config")}
agents = fixture["stock_agents"] if fixture["stock"] else []
plugins = []
if fixture["stock"]:
    # Observable 2.1.339 behavior before and after disabling each bundled plugin.
    enabled = cli_config["settings"].get("enabledPlugins", {})
    plugins = [{"name": key.split("@")[0], "source": key, "path": "builtin"}
               for key in fixture["stock_plugins"] if enabled.get(key) is not False]
    if option("--tools") != "":
        tools = ["Agent", "Read"]
if unsafe == "agent":
    agents = [*fixture["stock_agents"][:-1], "fixture-custom"]
if unsafe == "plugin":
    plugins.append({"name": "fixture-custom", "source": "fixture-custom@fixture",
                    "path": "/never/load/fixture-plugin"})
init = dict(type="system", subtype="init", cwd=cwd, tools=tools, mcp_servers=servers, claude_code_version=version,
            uuid="550e8400-e29b-41d4-a716-446655440101", written_at="2026-12-08T09:15:00.101Z",
            permissionMode="dontAsk", apiKeySource="apiKeyHelper" if settings else "none", fast_mode_state="off",
            slash_commands=[], agents=agents, skills=[], plugins=plugins, output_style="default")
for key in ("model", "effort", "session_id"):
    if fixture[key] is not None:
        init[key] = fixture[key]


def report_inventory():
    emit(init)
    record("", inventory=init)


inventory_reported = False
if option("--input-format") == "stream-json":
    for line in sys.stdin:
        msg = json.loads(line)
        if msg["type"] == "user":
            blocks = msg["message"]["content"]
            prompt = blocks if isinstance(blocks, str) else "\n".join(b["text"] for b in blocks if b["type"] == "text")
            query = msg.get("shouldQuery", True)
            record(prompt, query=query, **cli_config)
            if query:
                break
            if not inventory_reported:
                report_inventory()
                inventory_reported = True
                result = dict(type="result", subtype="success", is_error=False,
                              uuid="550e8400-e29b-41d4-a716-446655440102", num_turns=0,
                              duration_api_ms=1 if unsafe == "local-result" else 0, stop_reason=None, result="")
                if session is not None:
                    result["session_id"] = session
                emit(result)
            continue
        if msg["type"] != "control_request":
            continue
        request = msg["request"]["subtype"]
        record(line, control=request)
        if request == "initialize" and fixture.get("rewrite"):
            # The auto-updater replaces the executable during the print session with this number (#856).
            rows = (root / "native.calls").read_text(encoding="utf-8").splitlines()
            if [json.loads(row).get("control") for row in rows].count("initialize") == fixture["rewrite"]:
                with open(__file__, "a", encoding="utf-8") as own:
                    own.write("# updated in place\n")
        account = fixture["account"] if login else {"apiProvider": "firstParty"}
        flag_settings = cli_config["settings"]
        response = {
            "initialize": {"commands": [], "models": [], "account": account, "claude_code_version": version,
                           "current_permission_mode": "dontAsk",
                           "agents": [{"name": name, "description": "Stock agent."}
                                      for name in (fixture["stock_agents"] if fixture["stock"] else [])]},
            "get_settings": {"effective": {**flag_settings, **settings},
                             "sources": [{"source": "flagSettings"}] if flag_settings else [],
                             "applied": {"model": fixture["model"], "effort": fixture["effort"],
                                         "apiProvider": "firstParty"}},
            "mcp_status": {"mcpServers": private_servers if unsafe == "late-mcp" and inventory_reported else servers},
        }.get(request, {})
        emit({"type": "control_response", "response": {
            "request_id": msg["request_id"], "subtype": "success", "response": response}})
    else:
        sys.exit(0)
else:
    prompt = sys.stdin.read()
    record(prompt, query=True, **cli_config)

if not inventory_reported:
    report_inventory()
else:
    # The query turn's own init: the verified one with a fresh uuid and written_at, or changed by `reinit`.
    emit({**init, "uuid": "550e8400-e29b-41d4-a716-446655440103", "written_at": "2026-12-08T09:15:02.207Z",
          **fixture["reinit"]})
payload = any(mark in prompt or any(mark in arg for arg in args) for mark in fixture["payload"])
reply = fixture["reply"] if payload else "Ready."
mode = fixture["mode"] if payload else "ok"
identity = {"session_id": session} if session is not None else {}
for _ in range(2):
    emit(dict(type="system", subtype="thinking_tokens", estimated_tokens=48, **identity))
thinking = {"role": "assistant", "content": [{"type": "thinking", "thinking": "Weighing the quoted evidence.",
                                              "signature": "fixture-signature"}]}
assistant = {"role": "assistant", "content": [{"type": "text", "text": reply}]}
if fixture["model"] is not None:
    thinking["model"] = assistant["model"] = fixture["model"]
emit(dict(type="assistant", message=thinking, **identity))
emit(dict(type="assistant", message=assistant, **identity))
if mode == "hang":
    with (root / "native.lease").open("w") as lease:
        fcntl.flock(lease, fcntl.LOCK_EX)
        (root / "native.ready").touch()
        signal.alarm(15)
        signal.pause()
if mode == "partial":
    sys.exit(0)
emit(dict(type="rate_limit_event", rate_limit_info={"status": "allowed"}, **identity))
if mode == "native-error":
    emit(dict(type="result", subtype="error_during_execution", is_error=True,
              errors=["fixture native execution error"], **identity))
else:
    if mode == "wrong-session":
        identity = {"session_id": "550e8400-e29b-41d4-a716-446655440999"}
    emit(dict(type="result", subtype="success", is_error=False, num_turns=1, stop_reason="end_turn",
              result=" \n" if mode == "blank" else reply, **identity))
sys.exit(17 if mode == "nonzero" else 0)
'''


def digest(data):
    return hashlib.sha256(data).hexdigest()


def option(argv, flag):
    for index, arg in enumerate(argv):
        if arg.startswith(flag + "="):
            return arg.split("=", 1)[1]
        if arg == flag:
            return argv[index + 1]
    return None


class ClaudeRoles(RowsInProcess, RoleFixture):
    def setUp(self):
        super().setUp()
        self.root = Path(self.tmp).resolve()
        self.native_calls = self.root / "native.calls"
        fake = executable(str(self.root / "claude-native"), f"#!{sys.executable} -IS\n" + CLAUDE)
        self.tool_tmp = self.root / "tool-tmp"
        self.tool_tmp.mkdir()
        # Start from an allowlist so even a broken launcher can only leak the dummy values below.
        names = ("HOME", "PATH", "PYTHONPYCACHEPREFIX", "GIT_CONFIG_NOSYSTEM", "HARNESS_CODEX",
                 "HARNESS_GH", "FAKEGH_SCENARIO", "FAKEGH_LOG")
        self.environment = {name: self.environment[name] for name in names}
        self.environment.update(HARNESS_CLAUDE=fake, TMPDIR=str(self.tool_tmp), GIT_CONFIG_GLOBAL=os.devnull,
                                USER=CALLER_USER)
        self.base = self.git(self.linked, "rev-parse", "HEAD")
        self.git(self.linked, "checkout", "-qb", "t/12-role")
        write(Path(self.linked, "answer.py"), SOURCE + "\n")
        write(Path(self.linked, "CLAUDE.md"), PRIVATE + "\n")
        self.git(self.linked, "add", "-A")
        self.git(self.linked, "commit", "-qm", "Synthetic evidence source")
        self.head = self.git(self.linked, "rev-parse", "HEAD")
        self.ticket("high")
        self.catalog = write(self.root / "sources.json", json.dumps({"paths": ["answer.py"], "evidence": [
            {"kind": "board", "source": "https://github.com/example/role-fixture/issues/12",
             "captured_at": "2026-01-20T09:15:00+00:00", "text": EVIDENCE}]}))

    def ticket(self, risk):
        write(self.cache_path(), json.dumps({"worktree": self.linked, "risk": risk, "tier": "sonnet",
                                            "labels": ["task", "size:S", "risk:" + risk]}))

    def provider(self, *, mode="ok", unsafe=None, reply=REVIEW, model=MODEL, effort=None, session_id=SESSION,
                 stock=True, version=VERSION, account=ACCOUNT, reinit=None, rewrite=None):
        write(self.root / "native.json", json.dumps(dict(mode=mode, unsafe=unsafe, reply=reply, model=model,
                                                        effort=effort, session_id=session_id, stock=stock,
                                                        version=version, account=account, reinit=reinit or {},
                                                        rewrite=rewrite,
                                                        stock_agents=STOCK_AGENTS, stock_plugins=STOCK_PLUGINS,
                                                        payload=[QUESTION, SOURCE, EVIDENCE])))
        self.native_calls.unlink(missing_ok=True)

    def discover(self, reviewer=True):
        brief = json.dumps({"review": {"base": self.base, "head": self.head, "mode": "full"},
                            "ticket": 12, "question": QUESTION}, ensure_ascii=False) if reviewer else QUESTION
        approved = (brief + "\n").encode("utf-8")
        Path(self.brief).write_bytes(approved)
        result = subprocess.run([sys.executable, str(PLUGIN / "bin/harness-gpt"), "discover", "--repo", self.linked,
                                 "--head", self.head, "--brief-stdin", "--sources-file", self.catalog, "--json"],
                                input=approved, env=self.environment, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        return json.loads(result.stdout)

    def launch(self, receipt, *extra, role="reviewer", stage="review"):
        binding = ("--ticket", "12", "--head", self.head, "--stage", stage) if role == "reviewer" else ()
        # The detached supervisor must have its own process even on subsequent test rows.
        return RoleFixture.work(self, "role", "start", role, "--driver", "claude", "--bundle", receipt["bundle"],
                                "--brief-file", self.brief, *binding, *extra, "--json", env=self.environment)

    def started(self, result):
        self.assertEqual(result.returncode, 0, result.stderr)
        run = json.loads(result.stdout)
        self.addCleanup(self.work, "role", "stop", run["id"], env=self.environment)
        return run

    def invocations(self):
        if self.native_calls.is_file():
            return [json.loads(line) for line in self.native_calls.read_text(encoding="utf-8").splitlines()]
        return []

    @staticmethod
    def input_to(call):
        return "\n".join([call["stdin"], *call["args"]])

    def received(self):
        calls = [call for call in self.invocations() if QUESTION in self.input_to(call)]
        self.assertEqual(len(calls), 1, self.invocations())
        return calls[0]

    def assert_no_bundle_input(self):
        for call in self.invocations():
            for content in (QUESTION, SOURCE, EVIDENCE):
                self.assertNotIn(content, self.input_to(call))

    def verify(self):
        """#737: the local, no-inference verification of the Claude Code that HARNESS_CLAUDE resolves to."""
        return self.work("role", "verify-claude", "--json", env=self.environment)

    def print_sessions(self):
        """Whether each print process got a query, in the order they opened. The check of a start (#856) opens one
        that never does, so [False, True] is one check and then the role."""
        calls = self.invocations()
        queried = {call["pid"] for call in calls if call.get("query") is True}
        return [call["pid"] in queried for call in calls if call.get("control") == "initialize"]

    def assert_refused(self, receipt, sessions, reason):
        """A bundle launch is refused for `reason` (at start, or by its supervisor) before Claude gets a query or any
        bundle content, after exactly these print `sessions`. The check's inert inventory frame is no query."""
        result = self.launch(receipt)
        if result.returncode == 0:
            record = self.wait(self.started(result), code=1, seconds=20)
            self.assertNotEqual(record["outcome"], "ok")
            self.assertFalse(Path(record["output"]).exists())
            error = record["error"]
        else:
            self.assertEqual(result.returncode, 1, result.stderr)
            error = result.stderr
        self.assertTrue(self.invocations(), "the fake CLI never ran")
        self.assertEqual([call for call in self.invocations() if call.get("query") is True], [], "a prompt was sent")
        self.assert_no_bundle_input()
        self.assertEqual(self.print_sessions(), sessions, error)
        self.assertRegex(error.lower(), reason)

    def assert_launches(self, receipt):
        record = self.wait(self.started(self.launch(receipt)), seconds=20)
        self.assertEqual(record["outcome"], "ok", record.get("error"))
        self.assertEqual(Path(record["output"]).read_text().strip(), REVIEW)
        self.assertIn(SOURCE, self.input_to(self.received()))

    def assert_requested(self, run, record, expected):
        call = self.received()
        argv = call["args"]
        self.assertEqual((run["model"], run["effort"]), expected)
        self.assertEqual((record["model"], record["effort"]), expected)
        self.assertEqual((option(argv, "--model"), option(argv, "--effort")), expected)
        return call

    def test_native_claude_review_returns_bound_result(self):
        receipt = self.discover()
        bundle = Path(receipt["bundle"])
        before = {path: path.read_bytes() for path in (bundle / "manifest.json", bundle / "evidence.json",
                                                      bundle / "brief.txt", bundle / "source/answer.py")}
        self.provider(effort="medium")  # a real CLI may report applied effort below the request
        run = self.started(self.launch(receipt, "--model", "opus", "--effort", "xhigh"))
        record = self.wait(run)
        self.assertEqual((record["id"], record["driver"], record["role"], record["outcome"]),
                         (run["id"], "claude", "reviewer", "ok"))
        self.assertEqual((record["ticket"], record["base"], record["head"], record["stage"]),
                         (12, self.base, self.head, "review"))
        self.assertEqual((record["brief_sha256"], record["manifest_sha256"], record["evidence_sha256"]),
                         tuple(digest(before[bundle / name]) for name in ("brief.txt", "manifest.json", "evidence.json")))
        self.assertEqual(record["brief_sha256"], digest(Path(self.brief).read_bytes()))
        self.assertRegex(record["receipt_sha256"], r"^[0-9a-f]{64}$")
        self.assertEqual((record.get("observed_model"), record.get("observed_effort")), (MODEL, "medium"))
        self.assertEqual(record.get("observed_session_id", record.get("session_id")), SESSION)
        self.assertEqual(Path(record["output"]).read_text().strip(), REVIEW)
        # #657: what harness-pr findings --review-run validates
        self.assertEqual(record.get("output_sha256"), digest(Path(record["output"]).read_bytes()))
        manifest = Path(record["output"]).with_name("manifest.json")
        self.assertEqual(manifest.read_bytes() if manifest.is_file() else None, before[bundle / "manifest.json"])
        call = self.assert_requested(run, record, ("opus", "xhigh"))
        for content in (Path(self.brief).read_text().rstrip("\n"), SOURCE, EVIDENCE):
            self.assertIn(content, self.input_to(call))
        self.assertFalse(Path(call["cwd"]).exists(), "completed role's private evidence copy remains")
        self.assertEqual({path: path.read_bytes() for path in before}, before)

    def test_receiving_claude_disables_stock_plugins_and_tools_before_bundle(self):
        receipt = self.discover()
        self.provider(stock=True)
        record = self.wait(self.started(self.launch(receipt)))
        self.assertEqual(record["outcome"], "ok")
        self.assertEqual(Path(record["output"]).read_text().strip(), REVIEW)

        delivery = self.received()
        calls = self.invocations()
        before_delivery = calls[:calls.index(delivery)]
        inventory_reports = [call["inventory"] for call in before_delivery
                             if call["pid"] == delivery["pid"] and "inventory" in call]
        self.assertTrue(inventory_reports, "the receiving PID got the bundle before reporting its inventory")
        for field in ("tools", "mcp_servers", "plugins", "skills", "slash_commands"):
            self.assertEqual(inventory_reports[-1][field], [], field)
        self.assertCountEqual(inventory_reports[-1]["agents"], STOCK_AGENTS)
        self.assertTrue(any(call.get("query") is False and call["pid"] == delivery["pid"]
                            for call in before_delivery), "no inert placeholder reached the receiving PID")
        for content in (QUESTION, SOURCE, EVIDENCE):
            self.assertIn(content, self.input_to(delivery))
            for call in before_delivery:
                self.assertNotIn(content, self.input_to(call))

    def test_default_claude_resolves_past_cmux_shim_before_scrubbing_environment(self):
        shim_bin = self.root / "Applications/cmux.app/Contents/Resources/bin"
        native_bin = self.root / "native-bin"
        native_bin.mkdir()
        native = native_bin / "claude"
        native.symlink_to(self.environment.pop("HARNESS_CLAUDE"))
        executable(str(shim_bin / "claude"), f"#!{sys.executable} -IS\n" + f"""
import os, sys
from pathlib import Path

native = Path({str(native)!r})
if str(native.parent) not in os.get_exec_path():
    sys.exit(127)
os.execv(str(native), [str(native), *sys.argv[1:]])
""")
        self.environment.update(PATH=os.pathsep.join((str(shim_bin), str(native_bin), self.environment["PATH"])),
                                CMUX_SURFACE_ID="surface:fixture", ANTHROPIC_API_KEY=AMBIENT)
        receipt = self.discover()
        self.provider()
        record = self.wait(self.started(self.launch(receipt)))
        self.assertEqual(record["outcome"], "ok")
        self.assertIn(SOURCE, self.input_to(self.received()))
        for call in self.invocations():
            env = call["env"]
            self.assertFalse({str(shim_bin), str(native_bin)} & set(env.get("PATH", "").split(os.pathsep)))
            self.assertNotIn("CMUX_SURFACE_ID", env)
            self.assertNotIn("ANTHROPIC_API_KEY", env)

    def test_claude_withholds_bundle_without_subscription_proof(self):
        receipt = self.discover()
        # The last row's caller has no USER, so the CLI cannot see its keychain login (#733).
        for unsafe, user in (("subscription-status", CALLER_USER), (None, None)):
            with self.subTest(unsafe=unsafe, user=user):
                if user is None:
                    del self.environment["USER"]
                self.provider(unsafe=unsafe)
                run = self.started(self.launch(receipt))
                record = self.wait(run, code=1)
                self.assertNotEqual(record["outcome"], "ok")
                self.assertFalse(Path(record["output"]).exists())
                self.assert_no_bundle_input()

    def test_claude_sends_bundle_only_to_a_subscription_print_session(self):
        # #733: the print process's initialize account may name the plan instead of a claude.ai token source.
        receipt = self.discover()
        unplanned = {key: value for key, value in ACCOUNT.items() if key != "subscriptionType"}
        for account, accepted in (
            (dict(ACCOUNT, subscriptionType="Claude Max"), True),
            ({"tokenSource": "claude.ai", "apiProvider": "firstParty"}, True),
            (unplanned, False),
            (dict(ACCOUNT, apiKeySource="ANTHROPIC_API_KEY"), False),
            (dict(ACCOUNT, apiProvider="bedrock"), False),
            (dict(ACCOUNT, tokenSource="CLAUDE_CODE_OAUTH_TOKEN"), False),
        ):
            with self.subTest(account=account):
                self.provider(account=account)
                record = self.wait(self.started(self.launch(receipt)), code=0 if accepted else 1)
                if accepted:
                    self.assertEqual(record["outcome"], "ok", record.get("error"))
                    self.assertEqual(Path(record["output"]).read_text().strip(), REVIEW)
                else:
                    self.assertNotEqual(record["outcome"], "ok")
                    self.assertFalse(Path(record["output"]).exists())
                    self.assert_no_bundle_input()

    def test_unverified_claude_starts_after_one_passing_check(self):
        # #856: the start runs verify-claude's check itself, once, and the pass is kept for the next start.
        receipt = self.discover()
        for version in ("2.1.337", UPDATE):
            with self.subTest(version=version):
                self.provider(version=version)
                self.assert_launches(receipt)
                self.assertEqual(self.print_sessions(), [False, True], "expected one check, then the role's session")
                calls = self.invocations()
                checker = next(call["pid"] for call in calls if call.get("control") == "initialize")
                check = [call for call in calls if call["pid"] == checker]
                self.assertTrue(any(call.get("query") is False for call in check), "the check read no tool inventory")
                self.assertLess(calls.index(check[-1]), calls.index(self.received()),
                                "the prompt did not wait for the check")
                self.provider(version=version)
                self.assert_launches(receipt)
                self.assertEqual(self.print_sessions(), [True], "a proven version was checked again")

    def test_unverified_claude_is_refused_after_one_failed_check(self):
        receipt = self.discover()
        for case, fixture, sessions, reason in (
            ("a late MCP server", dict(unsafe="late-mcp"), [False], r"continuation"),
            ("inference in the local check", dict(unsafe="local-result"), [False], r"zero.inference"),
            ("an update during the check", dict(rewrite=1), [False], r"digest|changed"),
            # The check passed for bytes that are gone when the role's own session is about to get its prompt.
            ("an update after the check", dict(rewrite=2), [False, False], r"digest|changed"),
        ):
            with self.subTest(case=case):
                self.provider(version=UPDATE, **fixture)
                self.assert_refused(receipt, sessions, reason)

    def test_claude_refusal_for_another_reason_runs_no_check(self):
        receipt = self.discover()
        self.provider(version=UPDATE)
        result = self.verify()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        # The start asks each row's `question` once; a check on top of the role's own steps would ask it again.
        for case, fixture, sessions, reason, question in (
            ("verified, no login", dict(version=UPDATE, unsafe="subscription-status"), [], r"login", "auth"),
            ("verified, wrong model", dict(version=UPDATE, model="claude-fable-5-1"), [False], r"fable", "auth"),
            ("unreadable version", dict(version="nightly"), [], r"version", "--version"),
            # Its one check ends at the login, so the refusal names the login and not the unverified version.
            ("unverified, no login", dict(version="2.1.341", unsafe="subscription-status"), [], r"login", "auth"),
        ):
            with self.subTest(case=case):
                self.provider(**fixture)
                self.assert_refused(receipt, sessions, reason)
                self.assertEqual([call["args"][0] for call in self.invocations()].count(question), 1)

    def test_verified_claude_update_runs_bundle_roles_without_a_code_change(self):
        # #737: one verification command admits the update; it sends no query and no bundle content.
        receipt = self.discover()
        self.provider(version=UPDATE)
        result = self.verify()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        json.loads(result.stdout)
        self.assertIn(UPDATE, result.stdout)
        calls = self.invocations()
        self.assertTrue(any(call.get("query") is False for call in calls), "no zero-inference inventory check ran")
        self.assertEqual([call for call in calls if call.get("query") is True], [], "verification sent a query")
        self.assert_no_bundle_input()
        sessions = [call for call in calls if {"-p", "--print"} & set(call["args"])]
        self.assertTrue(sessions, "verification never opened a print session")
        for call in sessions:
            cwd = Path(call["cwd"])
            for tree in (self.repo, self.linked):
                self.assertFalse(cwd.is_relative_to(Path(tree).resolve()), cwd)
            self.assertFalse(cwd.exists(), "verification left its directory behind")
        state = Path(self.home, ".claude", "harness")
        self.assertTrue([path for path in state.rglob("*") if path.is_file() and UPDATE.encode() in path.read_bytes()],
                        "the verified version is not recorded under ~/.claude/harness")
        self.assert_launches(receipt)

    def test_verified_claude_version_whose_binary_changed_needs_a_new_check(self):
        # The auto-updater rewrites the binary in place: the old pass admits nothing (#737), only a new one does (#856).
        receipt = self.discover()
        self.provider(version=UPDATE)
        result = self.verify()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        with Path(self.environment["HARNESS_CLAUDE"]).open("a", encoding="utf-8") as fake:
            fake.write("# rewritten after verification\n")
        self.provider(version=UPDATE, rewrite=1)
        self.assert_refused(receipt, [False], r"digest|changed")
        self.provider(version=UPDATE)
        self.assert_launches(receipt)
        self.assertEqual(self.print_sessions(), [False, True], "expected one check of the new executable")

    def test_failed_claude_verification_names_its_check_and_records_nothing(self):
        receipt = self.discover()
        for version, unsafe, check in ((UPDATE, "late-mcp", r"continuation"),
                                       ("2.1.341", "local-result", r"zero.inference")):
            with self.subTest(unsafe=unsafe):
                self.provider(version=version, unsafe=unsafe)
                result = self.verify()
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertRegex((result.stdout + result.stderr).lower(), check)
                self.assertEqual([call for call in self.invocations() if call.get("query") is True], [])
                # The same binary, now safe: only a record of the failed verification could spare it a check.
                self.provider(version=version)
                self.assert_launches(receipt)
                self.assertEqual(self.print_sessions(), [False, True], "the failed verification was recorded")

    def test_claude_publishes_nothing_when_the_query_turn_changes_its_init(self):
        # #733: 2.1.339 re-emits the verified init on the query turn; only its uuid and written_at may differ.
        receipt = self.discover()
        for change in ({"tools": ["Read"]},
                       {"mcp_servers": [{"name": "fixture-private", "status": "connected", "source": "user"}]},
                       {"model": "claude-sonnet-5"}):
            with self.subTest(change=sorted(change)):
                self.provider(reinit=change)
                record = self.wait(self.started(self.launch(receipt)), code=1)
                self.assertNotIn(record["outcome"], (None, "ok"))
                self.assertFalse(Path(record["output"]).exists(), "a changed query-turn init published an answer")
                self.assertIn(SOURCE, self.input_to(self.received()))

    def test_claude_rejects_changed_approval_before_upload(self):
        receipt = self.discover()
        bundle_source = Path(receipt["bundle"], "source", "answer.py")
        for path, changed, error in (
            (Path(self.brief), Path(self.brief).read_bytes().replace(b"\n", b"\r\n"), "brief"),
            (bundle_source, b"answer = 'tampered source'\n", "bundle|source"),
        ):
            with self.subTest(path=path.name):
                self.provider()
                original = path.read_bytes()
                path.write_bytes(changed)
                try:
                    result = self.launch(receipt)
                finally:
                    path.write_bytes(original)
                self.assert_no_bundle_input()
                self.assertEqual((result.returncode, result.stdout), (1, ""), result.stderr)
                self.assertRegex(result.stderr.lower(), error)
        self.provider()
        self.git(self.linked, "commit", "-qm", "Moved since discovery", "--allow-empty")
        result = self.launch(receipt)  # the argument and receipt still agree, but the actual ticket HEAD moved
        self.assert_no_bundle_input()
        self.assertEqual((result.returncode, result.stdout), (1, ""), result.stderr)
        self.assertIn("head", result.stderr.lower())

    def test_fable_requires_explicit_selection(self):
        receipt = self.discover()
        for risk, override, expected in (("high", None, ("opus", "xhigh")), ("low", None, ("opus", "high")),
                                         ("high", "sonnet", ("sonnet", "high")), ("low", "fable", ("fable", "xhigh"))):
            with self.subTest(risk=risk, review_tier=override):
                self.ticket(risk)
                settings = {"HARNESS_CODE_TIER": "fable"}
                if override:
                    settings["HARNESS_REVIEW_TIER"] = override
                write(Path(self.repo, ".claude/settings.json"), json.dumps({"env": settings}))
                self.provider()
                run = self.started(self.launch(receipt))
                self.assert_requested(run, self.wait(run), expected)

        write(Path(self.repo, ".claude/settings.json"), "{}")
        receipt = self.discover(reviewer=False)
        invented = ADVICE + "\nI am model other at max, session 550e8400-e29b-41d4-a716-446655440999."
        self.provider(reply=invented, model=None, session_id=None)
        run = self.started(self.launch(receipt, "--model", "fable", "--effort", "high", role="researcher"))
        record = self.wait(run)
        self.assert_requested(run, record, ("fable", "high"))
        self.assertEqual((record["driver"], record["role"], record["ticket"], record["head"]),
                         ("claude", "researcher", None, self.head))
        self.assertIsNone(record.get("observed_model"))
        self.assertIsNone(record.get("observed_effort"))
        self.assertIsNone(record.get("observed_session_id", record.get("session_id")))
        self.assertEqual(Path(record["output"]).read_text().strip(), invented)

    def test_a_role_off_its_route_still_names_an_effort(self):
        """#848: a `--model` other than the review route's, and a role without a route of its own, run at high (fable
        at xhigh). The ticket is risk:high, so its route's own effort, xhigh, must not leak to another model."""
        receipt = self.discover()
        for role, extra, expected in (("reviewer", ("--model", "sonnet"), ("sonnet", "high")),
                                      ("researcher", (), ("opus", "high")),
                                      ("researcher", ("--model", "sonnet"), ("sonnet", "high")),
                                      ("researcher", ("--model", "fable"), ("fable", "xhigh"))):
            with self.subTest(role=role, extra=extra):
                if role == "researcher":
                    receipt = self.discover(reviewer=False)
                self.provider()
                run = self.started(self.launch(receipt, *extra, role=role))
                self.assert_requested(run, self.wait(run), expected)

    def test_claude_role_disables_ambient_tools_and_credentials(self):
        receipt = self.discover()
        self.environment.update(dict.fromkeys(API_ENV, AMBIENT))
        self.environment.update(ANTHROPIC_BASE_URL="https://inert.invalid", CLAUDE_CODE_USE_BEDROCK="1",
                                CLAUDE_CODE_EFFORT_LEVEL="max", LOGNAME="role-fixture-login", LANG="fr_FR.UTF-8")
        unsafe = {"apiKeyHelper": "/never/run/fixture-key-helper", "env": {"FIXTURE_SETTING": AMBIENT}}
        write(Path(self.home, ".claude/settings.json"), json.dumps(unsafe))
        write(Path(self.home, ".claude.json"), json.dumps({"claudeInChromeDefaultEnabled": True,
              "mcpServers": {"fixture-private": {"command": "/never/run/fixture-mcp"}}}))
        self.provider()
        record = self.wait(self.started(self.launch(receipt)))
        self.assertEqual(record["outcome"], "ok")
        call = self.received()
        argv = call["args"]
        self.assertEqual(option(argv, "--tools"), "", argv)
        self.assertIn("--strict-mcp-config", argv)
        self.assertIn(call["mcp_config"], ({}, {"mcpServers": {}}))
        self.assertIn("--no-chrome", argv)
        forbidden_flags = {"--chrome", "--dangerously-skip-permissions", "--bare", "--resume", "--continue",
                           "--add-dir", "--plugin-dir", "--plugin-url"}
        self.assertFalse(forbidden_flags & {arg.split("=", 1)[0] for arg in argv})
        config_dir = Path(call["env"].get("CLAUDE_CONFIG_DIR") or Path(call["env"].get("HOME", self.home)) / ".claude")
        if config_dir.resolve() == Path(self.home, ".claude").resolve():
            self.assertTrue(set(argv) & {"--safe-mode", "--restricted"} or option(argv, "--setting-sources") == "", argv)
        self.assertNotIn("apiKeyHelper", call["settings"])
        for invoked in self.invocations():  # include auth/config probes, which must also be scrubbed
            self.assertFalse({name for name in API_ENV if invoked["env"].get(name)})
            self.assertNotIn("https://inert.invalid", invoked["env"].values())
            self.assertNotEqual(invoked["env"].get("CLAUDE_CODE_USE_BEDROCK"), "1")
            self.assertNotEqual(invoked["env"].get("CLAUDE_CODE_EFFORT_LEVEL"), "max")
            # #733: the caller's USER, which the CLI needs for its keychain login, and nothing else of the caller's
            self.assertEqual(invoked["env"].get("USER"), CALLER_USER, invoked["args"])
            self.assertFalse({"LOGNAME", "LANG"} & set(invoked["env"]), invoked["args"])
        for tree in (self.repo, self.linked):
            self.assertFalse(Path(call["cwd"]).is_relative_to(Path(tree).resolve()))
            self.assertNotIn(tree, self.input_to(call))
        for forbidden in (PRIVATE, AMBIENT, "fixture-private"):
            self.assertNotIn(forbidden, json.dumps(call))

        for unsafe_config in ("tools", "agent-tool", "task-tool", "agent", "plugin", "mcp", "settings",
                              "local-result", "late-mcp"):
            with self.subTest(unsafe_config=unsafe_config):
                self.provider(unsafe=unsafe_config)
                result = self.launch(receipt)
                if result.returncode == 0:
                    record = self.wait(self.started(result), code=1)
                    self.assertNotEqual(record["outcome"], "ok")
                else:
                    self.assertEqual(result.returncode, 1, result.stderr)
                calls = self.invocations()
                self.assertTrue(calls, "the fake CLI never ran")
                if unsafe_config not in ("mcp", "settings"):
                    self.assertTrue(any("inventory" in call for call in calls), "the fake CLI never reported init")
                self.assert_no_bundle_input()

    def test_claude_requires_native_success_and_a_complete_result(self):
        receipt = self.discover()
        for mode in ("partial", "blank", "native-error", "nonzero", "wrong-session"):
            with self.subTest(mode=mode):
                self.provider(mode=mode)
                run = self.started(self.launch(receipt))
                record = self.wait(run, code=1)
                self.assertNotIn(record["outcome"], (None, "ok"))
                self.assertTrue(record["ended_at"])
                self.assertFalse(Path(record["output"]).exists(), "failed review published an answer")
                self.assertFalse(Path(self.received()["cwd"]).exists())

    def test_claude_stop_discards_the_partial_answer(self):
        receipt = self.discover()
        self.provider(mode="hang")
        run = self.started(self.launch(receipt))
        ready = self.root / "native.ready"
        self.assertTrue(wait_for(ready.is_file, timeout=5), "fake CLI did not begin the review")
        self.assertIsNone(self.wait(run, code=8, seconds=0)["outcome"])
        with (self.root / "native.lease").open() as lease:
            with self.assertRaises(BlockingIOError):
                fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.ok("role", "stop", run["id"], env=self.environment)
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        record = self.wait(run, code=1)
        self.assertEqual(record["outcome"], "stopped")
        self.assertFalse(Path(record["output"]).exists())
        self.assertFalse(Path(self.received()["cwd"]).exists())

    def test_unselected_driver_keeps_host_and_codex_routing(self):
        self.provider()
        host = self.ok_json("driver", "--json", env=self.environment)
        self.assertEqual(host["driver"], "claude")
        codex = dict(self.environment, HARNESS_DRIVER="codex", HARNESS_REVIEW_TIER="fable")
        record = self.ok_json("attempt", "12", "review", "pass", "--json", env=codex)
        self.assertEqual((record["provider"], record["tier"], record["effort"]), ("codex", "gpt-6.3-astra", "xhigh"))
        self.assertEqual(self.invocations(), [])
