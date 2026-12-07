"""Bundle-backed Codex roles through the public start, wait and stop commands (#654)."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch

from work_roles_support import CREDS, FAKE, PLUGIN, RoleFixture
from work_support import RowsInProcess, executable, setUpModule, tearDownModule

SOURCE = "fixture_value = 'approved bundle source'\n"
EVIDENCE = "The board approved using the synthetic value."
UNSELECTED = "Instructions from the live checkout must stay local."
PROJECT_VALUE = "fixture application setting outside the bundle"
PROVIDER_ERROR = "Fixture provider lost access to the requested model."
REVIEW = '[]\n\nVERDICT: reviewed.'
RESEARCH = 'Confirmed by source/example.py: fixture_value returns the approved bundle source.'

# Keep fixture controls beside the fake binary so they need not reach any provider's environment.
CODEX = r'''
import json, os, shlex, signal, subprocess, sys
from pathlib import Path

root = Path(__file__).resolve().parent
fixture = json.loads((root / "provider.json").read_text())
args = sys.argv[1:]
if args == ["--version"]:
    print("codex-cli 0.174.0")
    sys.exit(0)
if "login" in args and "status" in args:
    print("Logged in using ChatGPT")
    sys.exit(0)
settings = dict(value.split("=", 1) for flag, value in zip(args, args[1:])
                if flag in ("-c", "--config") and "=" in value)
profile_name = settings.get("default_permissions", "").strip("\"'")
filesystem_key = f"permissions.{profile_name}.filesystem"
filesystem = {}
for key, raw in settings.items():
    if key == filesystem_key:
        # These overrides use a TOML inline table of quoted paths and access modes.
        lexer = shlex.shlex(raw, posix=True)
        lexer.whitespace += "{},="
        lexer.whitespace_split = True
        fields = list(lexer)
        filesystem.update(zip(fields[::2], fields[1::2]))
    elif key.startswith(filesystem_key + "."):
        path = shlex.split(key[len(filesystem_key) + 1:])[0]
        filesystem[path] = shlex.split(raw)[0]
if "app-server" in args:
    for line in sys.stdin:
        req = json.loads(line)
        if req["method"] == "initialized":
            continue
        if req["method"] == "config/read":
            config = {"model_provider": "openai", "shell_environment_policy": {
                "inherit": "all", "include_only": ["*"], "exclude": [], "ignore_default_excludes": True}}
            for key, raw in settings.items():
                if key.startswith("shell_environment_policy."):
                    config["shell_environment_policy"][key.split(".", 1)[1]] = json.loads(raw)
            if profile_name:
                # Codex 0.174.0 serializes these unset options as null in config/read.
                effective_filesystem = dict(filesystem, glob_scan_max_depth=None)
                network = dict.fromkeys((
                    "allow_local_binding", "allow_upstream_proxy", "dangerously_allow_all_unix_sockets",
                    "dangerously_allow_non_loopback_proxy", "domains", "enable_socks5", "enable_socks5_udp",
                    "mitm", "mode", "proxy_url", "socks_url", "transparent_tcp", "unix_sockets",
                ))
                network["enabled"] = json.loads(settings.get(f"permissions.{profile_name}.network.enabled", "null"))
                if fixture["profile_override"] == "missing-deny":
                    effective_filesystem = {path: access for path, access in effective_filesystem.items()
                                            if access not in ("deny", "none")}
                if fixture["profile_override"] == "network-enabled":
                    network["enabled"] = True
                profile = {"filesystem": effective_filesystem, "network": network}
                config.update(default_permissions=profile_name, permissions={profile_name: profile},
                              sandbox_mode=None, approval_policy="never", model=None, mcp_servers={})
            if fixture["observed_model"] is not None:
                config["model"] = fixture["observed_model"]
            result = {"config": config, "layers": [], "origins": {}}
        else:
            result = {"data": []}
        print(json.dumps({"id": req["id"], "result": result}), flush=True)
    sys.exit(0)
if "exec" in args:
    prompt = sys.stdin.read()
    cwd = Path.cwd()
    for flag in ("-C", "--cd"):
        if flag in args:
            cwd = (cwd / args[args.index(flag) + 1]).resolve()
    files = {}
    if cwd.is_relative_to(root):
        files = {p.relative_to(cwd).as_posix(): p.read_bytes().decode("utf-8", "replace")
                 for p in cwd.rglob("*") if p.is_file() and not p.is_symlink() and p.stat().st_size < 65536}
    if fixture["mode"] == "hang":
        child = subprocess.Popen([sys.executable, "-c",
            "import fcntl, signal, sys; f=open(sys.argv[1], 'w'); fcntl.flock(f, fcntl.LOCK_EX); "
            "signal.alarm(15); print('ready', flush=True); signal.pause()", str(root / "child.lease")],
            stdout=subprocess.PIPE)
        with child.stdout:
            assert child.stdout.readline() == b"ready\n"
    with (root / "calls").open("a") as f:
        print(json.dumps({"args": args, "prompt": prompt, "cwd": str(cwd), "env": dict(os.environ),
                          "files": files, "filesystem": filesystem}), file=f)
    if fixture["mode"] == "hang":
        signal.alarm(15)
        signal.pause()
    for flag in ("-o", "--output-last-message"):
        if flag in args:
            (cwd / args[args.index(flag) + 1]).write_text(fixture["reply"])
    print(json.dumps({"type": "thread.started", "thread_id": "550e8400-e29b-41d4-a716-446655440000"}))
    print(json.dumps({"type": "turn.started"}))
    if fixture["mode"] in ("unavailable", "failed-turn"):
        print(json.dumps({"type": "turn.failed", "error": {"message": fixture["reply"]}}))
        sys.exit(1 if fixture["mode"] == "unavailable" else 0)
    print(json.dumps({"type": "item.completed", "item": {"id": "item_0", "type": "agent_message",
                                                        "text": fixture["reply"]}}))
    print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 7, "output_tokens": 3}}))
    sys.exit(0)
os.environ["CALLS"] = str(root / "calls")
''' + FAKE


def digest(data):
    return hashlib.sha256(data).hexdigest()


class BundleRoles(RowsInProcess, RoleFixture):
    def setUp(self):
        super().setUp()
        self.root = Path(self.tmp).resolve()
        self.tool_tmp = self.root / "tool-tmp"
        self.tool_tmp.mkdir()
        inherited = ("HOME", "PATH", "PYTHONPYCACHEPREFIX", "GIT_CONFIG_NOSYSTEM", "HARNESS_CODEX", "HARNESS_GH",
                     "FAKEGH_SCENARIO", "FAKEGH_LOG")
        self.environment = {k: self.environment[k] for k in inherited}
        self.environment.update(TMPDIR=str(self.tool_tmp), GIT_CONFIG_GLOBAL=os.devnull,
                                FIXTURE_API_TOKEN="placeholder", **dict.fromkeys(CREDS, "placeholder"),
                                GOOGLE_APPLICATION_CREDENTIALS="/example/synthetic-credential.json")
        executable(self.fake, f"#!{sys.executable} -IS\n" + CODEX)
        root = Path(self.linked)
        self.main_head = self.git(self.repo, "rev-parse", "HEAD")
        self.git(self.linked, "checkout", "-qb", "t/12-role")
        (root / "example.py").write_text("# Previous review\n")
        self.git(self.linked, "add", "example.py")
        self.git(self.linked, "commit", "-qm", "Previous review")
        self.base = self.git(self.linked, "rev-parse", "HEAD")
        (root / "example.py").write_text(SOURCE)
        (root / "AGENTS.md").write_text(UNSELECTED)
        (root / ".claude").mkdir()
        (root / ".claude/settings.json").write_text(json.dumps({"env": {"FIXTURE_PROJECT_VALUE": PROJECT_VALUE}}))
        self.git(self.linked, "add", "-A")
        self.git(self.linked, "commit", "-qm", "Reviewed source")
        self.head = self.git(self.linked, "rev-parse", "HEAD")
        self.catalog = self.root / "sources.json"
        self.catalog.write_text(json.dumps({"paths": ["example.py"], "evidence": [
            {"kind": "board", "source": "https://github.com/example/role-fixture/issues/12",
             "captured_at": "2026-01-20T09:15:00+00:00", "text": EVIDENCE}]}))
        self.provider()

    def provider(self, mode="ok", reply=REVIEW, observed="gpt-6-astra-2026-11-28", *, profile_override=None):
        (self.root / "provider.json").write_text(json.dumps({"mode": mode, "reply": reply, "observed_model": observed,
                                                           "profile_override": profile_override}))

    def work(self, *args, env=None, cwd=None):
        # In-process table rows need the same private TMPDIR as a fresh subprocess.
        with patch.object(tempfile, "tempdir", str(self.tool_tmp)):
            return super().work(*args, env=env, cwd=cwd)

    def bundle(self, *, review=True, stage="fix"):
        if review:
            base = self.base if stage == "fix" else self.main_head
            brief = json.dumps({"review": {"base": base, "head": self.head}, "ticket": 12,
                                "question": "Does the fix retain the approved value?"}) + "\n"
        else:
            brief = "What value does the pinned source return?\n"
        Path(self.brief).write_text(brief)
        p = subprocess.run([sys.executable, str(PLUGIN / "bin/harness-gpt"), "discover", "--repo", self.linked,
                            "--head", self.head, "--brief-stdin", "--sources-file", str(self.catalog), "--json"],
                           input=brief, env=self.environment, capture_output=True, text=True, timeout=15)
        self.assertEqual(p.returncode, 0, p.stderr)
        return Path(json.loads(p.stdout)["bundle"])

    def launch(self, bundle, *, role="reviewer", head=None, stage="fix", model="gpt-6-astra", extra=(), refuse=False):
        # A successful start owns a detached process. Keep it outside the test runner as in dispatch tests.
        binding = ("--ticket", "12", "--stage", stage, "--head", head or self.head) if role == "reviewer" else ()
        args = ("role", "start", role, "--driver", "codex", "--bundle", str(bundle), "--brief-file", self.brief,
                "--model", model, *binding, *extra, "--json")
        if refuse:
            return self.work(*args, env=self.environment)
        return RoleFixture.work(self, *args, env=self.environment)

    def started(self, result):
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def received(self):
        return json.loads(self.calls.read_text().splitlines()[-1])

    def bundle_files(self, bundle):
        return {p.relative_to(bundle).as_posix(): p.read_bytes() for p in bundle.rglob("*") if p.is_file()}

    def assert_cleaned(self, bundle, call, before):
        self.assertEqual(self.bundle_files(bundle), before)
        self.assertTrue(bundle.is_dir())
        self.assertFalse(Path(call["cwd"]).exists(), "role's disposable evidence workspace remains")

    def assert_isolated(self, call):
        for tree in (self.repo, self.linked):
            self.assertFalse(Path(call["cwd"]).is_relative_to(Path(tree).resolve()))
            self.assertNotIn(tree, call["prompt"])
        self.assertFalse(set(CREDS + ("FIXTURE_API_TOKEN", "GOOGLE_APPLICATION_CREDENTIALS")) & call["env"].keys())
        self.assertFalse({str(PLUGIN / "bin"), str(PLUGIN / "shim")} &
                         set(call["env"].get("PATH", "").split(os.pathsep)))
        args = call["args"]
        self.assertTrue("--ignore-user-config" in args or "mcp_servers.probe.enabled=false" in args)
        toggles = {value for flag, value in zip(args, args[1:]) if flag == "--disable"}
        self.assertTrue({"hooks", "apps", "plugins"} <= toggles)
        self.assertNotIn("--add-dir", args)
        # Codex's legacy read-only sandbox can read the live checkout by absolute path. The named permissions
        # interface, also used by harness-gpt, scopes reads to its private workspace and runtime minimum.
        settings = dict(value.split("=", 1) for flag, value in zip(args, args[1:])
                        if flag in ("-c", "--config") and "=" in value)
        profile = settings.get("default_permissions", "").strip("\"'")
        filesystem = settings.get(f"permissions.{profile}.filesystem", "")
        self.assertIn('":workspace_roots"="read"', "".join(filesystem.split()))
        self.assertNotIn(":root", filesystem)
        self.assertNotIn("write", filesystem)
        self.assertEqual(settings.get(f"permissions.{profile}.network.enabled"), "false")

    def test_codex_role_uses_only_pinned_bundle(self):
        for role, requested, observed, reply in (
            ("reviewer", "gpt-6-astra", "gpt-6-astra-2026-11-28", REVIEW),
            ("researcher", "gpt-6.2-sol", None, RESEARCH + "\nI am model fixture-self-report."),
        ):
            with self.subTest(role=role):
                bundle = self.bundle(review=role == "reviewer")
                before = self.bundle_files(bundle)
                self.provider(reply=reply, observed=observed)
                run = self.started(self.launch(bundle, role=role, model=requested))
                record = self.wait(run)
                call = self.received()
                self.assertEqual((record["id"], record["role"], record["driver"], record["outcome"]),
                                 (run["id"], role, "codex", "ok"))
                self.assertEqual((run["model"], record["model"], record.get("observed_model")),
                                 (requested, requested, observed))
                self.assertEqual(record["head"], self.head)
                if role == "reviewer":
                    self.assertEqual((record["ticket"], record["base"], record["stage"]), (12, self.base, "fix"))
                else:
                    self.assertIsNone(record["ticket"])
                self.assertEqual(record["manifest_sha256"], digest(before["manifest.json"]))
                self.assertEqual(record["brief_sha256"], digest(Path(self.brief).read_bytes()))
                self.assertEqual(Path(record["output"]).read_text().strip(), reply.strip())
                if role == "reviewer":       # #657: what harness-pr findings --review-run validates
                    self.assertEqual(record.get("output_sha256"), digest(Path(record["output"]).read_bytes()))
                    manifest = Path(record["output"]).with_name("manifest.json")
                    self.assertEqual(manifest.read_bytes() if manifest.is_file() else None, before["manifest.json"])
                self.assertIn(Path(self.brief).read_text().strip(), call["prompt"])
                visible = call["prompt"] + "\n" + "\n".join(call["files"].values())
                self.assertIn(SOURCE.strip(), visible)
                self.assertIn(EVIDENCE, visible)
                self.assertNotIn(UNSELECTED, visible)
                self.assertNotIn(PROJECT_VALUE, json.dumps(call))
                self.assertNotIn(".git", call["files"])
                self.assert_isolated(call)
                self.assert_cleaned(bundle, call, before)

    def test_codex_role_accepts_normalized_isolation_profile(self):
        bundle = self.bundle(review=False)
        for override in (None, "missing-deny", "network-enabled"):
            with self.subTest(profile_override=override):
                self.calls.unlink(missing_ok=True)
                self.provider(reply=RESEARCH, observed=None, profile_override=override)
                run = self.started(self.launch(bundle, role="researcher"))
                result = self.work("role", "wait", run["id"], "--json", "--timeout", "5", env=self.environment)
                record = json.loads(result.stdout)
                expected = (0, "ok", True) if override is None else (1, "unavailable", False)
                self.assertEqual((result.returncode, record["outcome"], self.calls.exists()), expected, result.stderr)
                if override is None:
                    call = self.received()
                    home = Path(call["env"]["CODEX_HOME"])
                    workspace = Path(call["cwd"])
                    self.assertEqual(home.resolve().parent, workspace.resolve().parent)
                    self.assertNotEqual(home.resolve(), workspace.resolve())
                    filesystem = dict(call["filesystem"])
                    self.assertIn(filesystem.pop(str(home.resolve()), None), ("deny", "none"), call["filesystem"])
                    self.assertEqual(filesystem, {":minimal": "read", ":workspace_roots": "read"})
                    self.assertEqual(Path(record["output"]).read_text().strip(), RESEARCH)
                    self.assertIn(Path(self.brief).read_text().strip(), call["prompt"])

    def test_changed_bundle_or_head_starts_nothing(self):
        role_records = Path(self.cache_path()).parents[1] / "roles"
        for change in ("source", "rehashed-evidence", "symlink", "bundle-symlink", "brief", "head", "stage"):
            with self.subTest(change=change):
                bundle = self.bundle()
                source = bundle / "source/example.py"
                if change == "source":
                    source.write_text(SOURCE.replace("approved", "rejected"))
                if change == "rehashed-evidence":
                    # Recomputing the internal checksums must not create new caller approval.
                    data = json.loads((bundle / "evidence.json").read_bytes())
                    data[0]["text"] = "Replacement board capture."
                    (bundle / "evidence.json").write_text(json.dumps(data))
                    manifest_path = bundle / "manifest.json"
                    manifest = json.loads(manifest_path.read_bytes())
                    manifest["evidence"][0]["sha256"] = digest(data[0]["text"].encode())
                    manifest_path.write_text(json.dumps(manifest))
                if change == "symlink":
                    source.unlink()
                    source.symlink_to(Path(self.linked) / "example.py")  # identical bytes
                if change == "bundle-symlink":
                    alias = self.root / "symlinked-bundle"
                    alias.symlink_to(bundle, target_is_directory=True)
                    bundle = alias
                if change == "brief":
                    Path(self.brief).write_text("An unapproved replacement request.\n")
                head = self.base if change == "head" else self.head
                stage = "code" if change == "stage" else "fix"
                result = self.launch(bundle, head=head, stage=stage, refuse=True)
                self.assertEqual(result.stdout, "")
                self.assertFalse(self.calls.exists(), "Codex received a prompt after start should have refused")
                self.assertFalse(list(role_records.glob("*.json")))
                self.assertEqual(result.returncode, 1, result.stderr)
        self.wait(self.started(self.launch(self.bundle())))  # the same command accepts an intact bundle

    def test_role_failure_and_cancellation_are_not_empty_success(self):
        bundle = self.bundle(stage="review")
        before = self.bundle_files(bundle)
        for mode, reply, outcome in (("ok", REVIEW, "ok"), ("invalid", " \n", "invalid"),
                                     ("unavailable", PROVIDER_ERROR, "unavailable"),
                                     ("failed-turn", PROVIDER_ERROR, None),
                                     ("timeout", REVIEW, "timed-out"), ("stop", REVIEW, "stopped")):
            with self.subTest(mode=mode):
                self.calls.unlink(missing_ok=True)
                hanging = mode in ("timeout", "stop")
                self.provider("hang" if hanging else mode, reply)
                extra = ("--run-timeout", "1") if mode == "timeout" else ()
                run = self.started(self.launch(bundle, stage="review", extra=extra))
                if hanging:
                    self.addCleanup(self.work, "role", "stop", run["id"], env=self.environment)
                if mode == "stop":
                    live = self.wait(run, 8, 0)
                    self.assertIsNone(live["outcome"])
                    deadline = time.monotonic() + 5
                    while not self.calls.exists() and time.monotonic() < deadline:
                        time.sleep(0.02)
                    self.assertTrue(self.calls.exists(), "fake Codex never entered the role")
                    with (self.root / "child.lease").open() as lease:
                        with self.assertRaises(BlockingIOError):
                            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        self.ok("role", "stop", run["id"], env=self.environment)
                        fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
                record = self.wait(run, 0 if mode == "ok" else 1)
                if outcome is None:
                    self.assertNotIn(record["outcome"], (None, "ok"))
                else:
                    self.assertEqual(record["outcome"], outcome)
                if mode in ("unavailable", "failed-turn"):
                    self.assertIn(PROVIDER_ERROR, record.get("error", ""))
                if mode == "timeout":
                    with (self.root / "child.lease").open() as lease:
                        fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.assert_cleaned(bundle, self.received(), before)

    def test_legacy_role_keeps_start_json_and_wait_text(self):
        run = self.start("reviewer", "--ticket", "12", "--head", self.head)
        record = self.wait(run)
        self.assertEqual({key: record[key] for key in ("id", "role", "model", "effort", "pid", "log", "output")},
                         {key: run[key] for key in ("id", "role", "model", "effort", "pid", "log", "output")})
        text = self.ok("role", "wait", run["id"], "--timeout", "0", env=self.environment)
        self.assertEqual(text.stdout.strip(), run["output"])
