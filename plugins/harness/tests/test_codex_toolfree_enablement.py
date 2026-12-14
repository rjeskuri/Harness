"""Tests for Codex tool-free native binary resolution, live 0.174.0 config/read validation, and harness-codex verify-toolfree."""
from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

TESTS = Path(__file__).resolve().parent
PLUGIN = TESTS.parent
BIN = PLUGIN / "bin"
LIB = PLUGIN / "lib"

sys.path.insert(0, str(LIB))

FAKE_CODEX = r'''#!__PYTHON__ -IS
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
mode_file = Path(__file__).with_suffix(".mode")
mode = mode_file.read_text(encoding="utf-8").strip() if mode_file.is_file() else "ok"

if args == ["--version"]:
    print("codex-cli 0.174.0")
    sys.exit(0)
if args == ["debug", "models", "--bundled"]:
    print(json.dumps({
        "models": [
            {"slug": "gpt-6-astra", "tool_mode": "code_mode_only", "apply_patch_tool_type": "freeform",
             "experimental_supported_tools": ["clock.sleep"], "supports_search_tool": True, "use_responses_lite": True},
            {"slug": "gpt-6.2-sol", "tool_mode": "code_mode_only", "apply_patch_tool_type": "freeform",
             "experimental_supported_tools": ["clock.sleep"], "supports_search_tool": True, "use_responses_lite": True},
            {"slug": "gpt-6.2-astra", "tool_mode": "code_mode_only", "apply_patch_tool_type": "freeform",
             "experimental_supported_tools": ["clock.sleep"], "supports_search_tool": True, "use_responses_lite": True},
        ]
    }))
    sys.exit(0)

if "app-server" in args:
    chome = Path(os.environ["CODEX_HOME"])
    cfg_text = (chome / "config.toml").read_text(encoding="utf-8")
    model = "gpt-6-astra"
    for line in cfg_text.splitlines():
        if line.startswith("model = "):
            model = json.loads(line.split("=", 1)[1].strip())
    disabled = [args[i + 1] for i in range(len(args) - 1) if args[i] == "--disable"]
    features = dict.fromkeys(disabled, False)
    features.update({
        "network_proxy": None,
        "api_key_cyber_access_programs": True,
        "api_key_model_discovery": True,
        "auth_elicitation": True,
        "mcp_connection_sharing": True,
        "mcp_lazy_stdio_startup": True,
        "mcp_shared_repl_cwd": True,
        "mentions_v2": True,
    })
    if mode == "bad_feature":
        features["shell_tool"] = True
    effective = {
        "model": model,
        "model_provider": "openai",
        "approval_policy": "never",
        "sandbox_mode": "read-only",
        "web_search": "disabled",
        "cli_auth_credentials_store": "file",
        "check_for_update_on_startup": False,
        "analytics": {"enabled": False},
        "agents": {"enabled": False},
        "model_catalog_json": str(chome / "catalog.json"),
        "include_permissions_instructions": False,
        "include_environment_context": False,
        "include_apps_instructions": False,
        "include_collaboration_mode_instructions": False,
        "tools": {"web_search": None},
        "skills": {"include_instructions": False},
        "features": features,
    }
    user_layer_cfg = {
        "tools": {
            "experimental_request_user_input": {"enabled": False},
            "update_plan": {"enabled": False},
        }
    }
    layers = [
        {"name": {"type": "system", "file": "/etc/codex/config.toml"}, "config": {}},
        {"name": {"type": "user", "file": str(chome / "config.toml")}, "config": user_layer_cfg},
        {"name": {"type": "sessionFlags"}, "config": {"features": dict.fromkeys(disabled, False)}},
    ]
    for raw in sys.stdin:
        msg = json.loads(raw)
        method = msg.get("method")
        ident = msg.get("id")
        if method == "initialize":
            print(json.dumps({"id": ident, "result": {"userAgent": "codex_cli_rs/0.174.0"}}), flush=True)
        elif method == "config/read":
            print(json.dumps({"id": ident, "result": {"config": effective, "layers": layers}}), flush=True)
        elif method == "thread/start":
            print(json.dumps({"id": ident, "result": {"thread": {"id": "th-1"}, "model": model, "modelProvider": "openai"}}), flush=True)
        elif method == "turn/start":
            print(json.dumps({"id": ident, "result": {"turn": {"id": "tu-1"}}}), flush=True)
            if mode == "tool_item":
                print(json.dumps({"method": "item/started", "params": {"item": {"type": "commandExecution"}}}), flush=True)
            else:
                print(json.dumps({"method": "item/completed", "params": {"item": {"type": "agentMessage", "text": "OK"}}}), flush=True)
            print(json.dumps({"method": "turn/completed", "params": {"turn": {"id": "tu-1", "status": "completed", "error": None}}}), flush=True)
    sys.exit(0)

sys.exit(0)
'''


def _write_exec(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


class TestCodexToolfreeEnablement(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="harness-codex-tf-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name).resolve()

    def test_check_config_accepts_live_0_174_shape_and_rejects_extra_enabled_features(self):
        from harness_lib import codex_toolfree
        from harness_lib.cli import Problem

        chome = self.tmp / "codex-home"
        chome.mkdir()
        (chome / "catalog.json").write_text("{}\n", encoding="utf-8")
        (chome / "config.toml").write_text("\n", encoding="utf-8")

        base_features = dict.fromkeys(codex_toolfree.DISABLED_FEATURES, False)
        base_features.update({
            "network_proxy": None,
            "api_key_cyber_access_programs": True,
            "api_key_model_discovery": True,
            "auth_elicitation": True,
            "mcp_connection_sharing": True,
            "mcp_lazy_stdio_startup": True,
            "mcp_shared_repl_cwd": True,
            "mentions_v2": True,
        })

        def make_reply(*, features=None, tools=None, user_tools=None):
            cfg = dict(codex_toolfree.settings("gpt-6-astra", chome / "catalog.json"))
            cfg["tools"] = {"web_search": None} if tools is None else tools
            cfg["features"] = dict(base_features) if features is None else features
            user_cfg = {"tools": codex_toolfree.TOOLFREE_CONFIG["tools"] if user_tools is None else user_tools}
            layers = [
                {"name": {"type": "system", "file": "/etc/codex/config.toml"}, "config": {}},
                {"name": {"type": "user", "file": str(chome / "config.toml")}, "config": user_cfg},
                {"name": {"type": "sessionFlags"}, "config": {}},
            ]
            return {"config": cfg, "layers": layers}

        # Exact live 0.174.0 RPC response shape passes.
        codex_toolfree.check_config(make_reply(), chome, "gpt-6-astra")

        # Re-enabling a disabled feature is still refused.
        bad1 = dict(base_features, shell_tool=True)
        with self.assertRaises(Problem):
            codex_toolfree.check_config(make_reply(features=bad1), chome, "gpt-6-astra")

        # Unknown enabled feature outside the allowlist is still refused.
        bad2 = dict(base_features, unknown_new_tool_feature=True)
        with self.assertRaises(Problem):
            codex_toolfree.check_config(make_reply(features=bad2), chome, "gpt-6-astra")

        # Missing tools overrides in both top-level config and user layer is refused.
        with self.assertRaises(Problem):
            codex_toolfree.check_config(make_reply(user_tools={}), chome, "gpt-6-astra")

    def test_resolve_native_unwraps_codex_js_and_cmux_shim_but_keeps_plain_binary(self):
        from harness_lib import codex_toolfree

        npm_root = self.tmp / "opt" / "homebrew" / "lib" / "node_modules" / "@openai" / "codex"
        codex_js = _write_exec(npm_root / "bin" / "codex.js", "#!/usr/bin/env node\n")
        native = _write_exec(
            npm_root / "node_modules" / "@openai" / "codex-darwin-arm64" / "vendor" / "aarch64-apple-darwin" / "bin" / "codex",
            "#!/bin/sh\necho native\n",
        )
        hb_bin = self.tmp / "opt" / "homebrew" / "bin"
        hb_bin.mkdir(parents=True)
        (hb_bin / "codex").symlink_to(codex_js)

        cmux_dir = self.tmp / ".cmuxterm" / "cmux-cli-shims" / "TEST-UUID"
        cmux_shim = _write_exec(cmux_dir / "codex", "#!/bin/bash\nexec codex \"$@\"\n")

        # 1) Direct codex.js symlink resolves to the native vendor binary.
        self.assertEqual(codex_toolfree.resolve_native(str(hb_bin / "codex")), native.resolve())

        # 2) cmux shim resolves through remaining PATH entries to the native vendor binary.
        old_path = os.environ.get("PATH", "")
        os.environ["PATH"] = os.pathsep.join([str(cmux_dir), str(hb_bin), "/usr/bin", "/bin"])
        try:
            self.assertEqual(codex_toolfree.resolve_native(str(cmux_shim)), native.resolve())
        finally:
            os.environ["PATH"] = old_path

        # 3) Plain executable (like a test fake) is returned untouched.
        plain = _write_exec(self.tmp / "plain-codex", "#!/bin/sh\necho plain\n")
        self.assertEqual(codex_toolfree.resolve_native(str(plain)), plain.resolve())

    def test_harness_codex_verify_toolfree_writes_verified_record_and_rejects_bad_probe(self):
        from harness_lib import codex_toolfree

        home = self.tmp / "home"
        codex_home = home / ".codex"
        codex_home.mkdir(parents=True)
        (codex_home / "auth.json").write_text(json.dumps({"tokens": {"access_token": "fake"}}), encoding="utf-8")
        fake_codex = _write_exec(self.tmp / "fake-codex", FAKE_CODEX.replace("__PYTHON__", sys.executable))

        env = {
            "HOME": str(home),
            "CODEX_HOME": str(codex_home),
            "TMPDIR": str(self.tmp),
            "PATH": "/usr/bin:/bin",
            "HARNESS_CODEX": str(fake_codex),
            "PYTHONDONTWRITEBYTECODE": "1",
        }

        # 1) Failing probe (bad feature / unexpected tool item) writes nothing.
        mode_file = fake_codex.with_suffix(".mode")
        for bad_mode in ("bad_feature", "tool_item"):
            mode_file.write_text(bad_mode, encoding="utf-8")
            res_bad = subprocess.run(
                [sys.executable, str(BIN / "harness-codex"), "verify-toolfree", "--model", "gpt-6-astra", "--json"],
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertNotEqual(res_bad.returncode, 0, res_bad.stdout + res_bad.stderr)
            self.assertFalse((home / ".claude" / "harness" / "codex" / "toolfree.json").exists())
        mode_file.unlink(missing_ok=True)

        # 2) Passing probe verifies requested models and writes toolfree.json.
        res_ok = subprocess.run(
            [
                sys.executable, str(BIN / "harness-codex"), "verify-toolfree",
                "--model", "gpt-6-astra", "--model", "gpt-6.2-sol", "--json",
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(res_ok.returncode, 0, res_ok.stdout + res_ok.stderr)
        payload = json.loads(res_ok.stdout)
        self.assertTrue(payload["ok"], payload)
        record_file = home / ".claude" / "harness" / "codex" / "toolfree.json"
        self.assertTrue(record_file.is_file())
        saved = json.loads(record_file.read_text(encoding="utf-8"))
        self.assertEqual(len(saved["verified"]), 2)
        expected_sha = hashlib.sha256(fake_codex.read_bytes()).hexdigest()
        self.assertTrue(all(row["executable_sha256"] == expected_sha and row["profile"] == "chatgpt" for row in saved["verified"]))

        # 3) codex_toolfree.prepare() now accepts the recorded models cleanly!
        old_home = os.environ.get("HOME")
        old_chome = os.environ.get("CODEX_HOME")
        os.environ["HOME"] = str(home)
        os.environ["CODEX_HOME"] = str(codex_home)
        try:
            prep_root = self.tmp / "prep-root"
            prep_cwd = prep_root / "session"
            prep_cwd.mkdir(parents=True)
            info = codex_toolfree.prepare(prep_root, prep_cwd, str(fake_codex), "gpt-6-astra")
            self.assertEqual(info["executable_sha256"], expected_sha)
            self.assertEqual(info["profile"], "chatgpt")
        finally:
            if old_home is None:
                os.environ.pop("HOME", None)
            else:
                os.environ["HOME"] = old_home
            if old_chome is None:
                os.environ.pop("CODEX_HOME", None)
            else:
                os.environ["CODEX_HOME"] = old_chome

    def test_default_verify_models_includes_gpt_6_3_astra(self):
        from harness_lib import codex_toolfree
        self.assertIn("gpt-6.3-astra", codex_toolfree.DEFAULT_VERIFY_MODELS)


if __name__ == "__main__":
    unittest.main()
