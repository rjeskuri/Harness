"""Tests for in-process CLI dispatch, in-memory fakegh transport, and harness_lib statelessness (#781)."""
from __future__ import annotations

import ast
import glob
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN = os.path.dirname(HERE)
LIB = os.path.join(PLUGIN, "lib")
if HERE not in sys.path:
    sys.path.insert(0, HERE)
if LIB not in sys.path:
    sys.path.insert(0, LIB)

import fakegh  # noqa: E402
import gitrepo_support as gs  # noqa: E402
from harness_lib import cli as cli_mod  # noqa: E402
from harness_lib import gh as gh_mod  # noqa: E402


class InProcFakesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="harness-inproc-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.scenario = self.tmp / "scenario.json"
        self.gh_log = self.tmp / "gh.log"
        self.order_log = self.tmp / "order.log"
        self.fake_gh = self.tmp / "fakebin" / "gh"
        self.fake_gh.parent.mkdir(parents=True, exist_ok=True)
        self.fake_gh.write_text("#!/bin/sh\nexit 99\n", encoding="utf-8")
        self.fake_gh.chmod(0o755)

    def test_gh_run_and_batch_dispatch_fakegh_in_memory_without_subprocess(self) -> None:
        """Registered fakegh runs in memory through gh_run and GhBatch with zero subprocess spawns,
        recording identical FAKEGH_LOG and ORDER_LOG lines while falling back for unregistered binaries."""
        self.scenario.write_text(json.dumps({
            "calls": [
                {"match": ["repo", "view"], "stdout_json": {"nameWithOwner": "o/r"}},
                {"match": ["pr", "list"], "stdout_json": [{"number": 42, "title": "Fast PR"}]},
                {"match": ["issue", "list"], "stdout_json": [{"number": 7, "title": "Issue 7"}]},
            ]
        }), encoding="utf-8")
        gs.register_inproc_fakegh(str(self.fake_gh), order_log=True)
        self.assertTrue(hasattr(gh_mod, "_INPROC_RUNNER") and callable(gh_mod._INPROC_RUNNER),
                        "harness_lib.gh must expose _INPROC_RUNNER hook for in-memory fakegh")

        env = {
            "HOME": str(self.tmp),
            "HARNESS_GH": str(self.fake_gh),
            "FAKEGH_SCENARIO": str(self.scenario),
            "FAKEGH_LOG": str(self.gh_log),
            "ORDER_LOG": str(self.order_log),
        }
        with mock.patch.dict(os.environ, env, clear=False):
            with mock.patch.object(subprocess, "run", side_effect=AssertionError("subprocess.run spawned!")), \
                 mock.patch.object(subprocess, "Popen", side_effect=AssertionError("subprocess.Popen spawned!")):
                repo_data = gh_mod.gh_json(["repo", "view", "--json", "nameWithOwner"], cwd=str(self.tmp))
                self.assertEqual(repo_data, {"nameWithOwner": "o/r"})

                batch = gh_mod.GhBatch(
                    str(self.fake_gh),
                    [["pr", "list"], ["issue", "list"]],
                    cwd=str(self.tmp),
                    deadline=time.monotonic() + 5.0,
                    budget_seconds=5,
                )
                try:
                    rows = batch.results()
                finally:
                    batch.close()
                self.assertEqual(rows, [[{"number": 42, "title": "Fast PR"}], [{"number": 7, "title": "Issue 7"}]])

        logged = [json.loads(line)["argv"] for line in self.gh_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(logged, [["repo", "view", "--json", "nameWithOwner"], ["pr", "list"], ["issue", "list"]])
        ordered = self.order_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(ordered, [
            "gh repo view --json nameWithOwner",
            "gh pr list",
            "gh issue list",
        ])

    def test_cli_inproc_subprocess_intercepts_registered_helper_in_harness_work_and_pr(self) -> None:
        """harness_lib.cli._INPROC_SUBPROCESS allows registered sibling helpers (harness-board, sysctl) to run
        in memory inside harness-work and harness-pr without spawning child Python interpreters."""
        self.assertTrue(hasattr(cli_mod, "_INPROC_SUBPROCESS") and callable(cli_mod._INPROC_SUBPROCESS),
                        "harness_lib.cli must expose _INPROC_SUBPROCESS hook")
        custom_helper = self.tmp / "fakebin" / "custom-helper"
        custom_helper.write_text("#!/bin/sh\nexit 88\n", encoding="utf-8")
        custom_helper.chmod(0o755)
        calls = []

        def _handler(cmd, cwd, stdin, env):
            calls.append((cmd, stdin))
            return subprocess.CompletedProcess(cmd, 0, '{"ok": true}\n', "")

        gs.register_inproc_tool(str(custom_helper), _handler)
        res = cli_mod._INPROC_SUBPROCESS([str(custom_helper), "check", "--json"], str(self.tmp), "payload", os.environ)
        self.assertIsNotNone(res)
        self.assertEqual(res.returncode, 0)
        self.assertEqual(calls, [([str(custom_helper), "check", "--json"], "payload")])

        # Verify harness-work and harness-pr consult cli._INPROC_SUBPROCESS in their process wrappers.
        work_src = Path(PLUGIN, "bin", "harness-work").read_text(encoding="utf-8")
        pr_src = Path(PLUGIN, "bin", "harness-pr").read_text(encoding="utf-8")
        self.assertIn("_INPROC_SUBPROCESS", work_src, "harness-work run() must consult cli._INPROC_SUBPROCESS")
        self.assertIn("_INPROC_SUBPROCESS", pr_src, "harness-pr tool() must consult cli._INPROC_SUBPROCESS")

    def test_run_in_process_keeps_harness_lib_loaded_and_clears_lru_caches(self) -> None:
        """run_in_process keeps harness_lib imported across calls on the same lib tree while clearing @lru_cache."""
        board_bin = os.path.join(PLUGIN, "bin", "harness-board")
        r1 = gs.run_in_process(board_bin, args=("--help",))
        self.assertEqual(r1.returncode, 0)
        hl_before = sys.modules.get("harness_lib.gpt")
        if hl_before is None:
            import harness_lib.gpt as hl_before
        hl_before.codex_login("nonexistent-codex-binary-xyz")
        self.assertGreater(hl_before.codex_login.cache_info().currsize, 0)

        r2 = gs.run_in_process(board_bin, args=("--help",))
        self.assertEqual(r2.returncode, 0)
        self.assertIs(sys.modules.get("harness_lib.gpt"), hl_before)
        self.assertEqual(hl_before.codex_login.cache_info().currsize, 0,
                         "@lru_cache inside harness_lib must be cleared between in-process runs")

    def test_harness_lib_functions_do_not_mutate_module_globals(self) -> None:
        """AST guard: no function in harness_lib mutates module-level collections or rebinds globals
        (other than private test hooks prefixed with _INPROC_)."""
        for path in sorted(glob.glob(os.path.join(LIB, "harness_lib", "*.py"))):
            src = Path(path).read_text(encoding="utf-8")
            tree = ast.parse(src, path)
            top_names = set()
            for node in tree.body:
                if isinstance(node, ast.Assign):
                    for target in node.targets:
                        if isinstance(target, ast.Name) and not target.id.startswith("_INPROC_"):
                            top_names.add(target.id)
                elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                    if not node.target.id.startswith("_INPROC_"):
                        top_names.add(node.target.id)
            for fn in [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]:
                for node in ast.walk(fn):
                    if isinstance(node, ast.Global):
                        allowed = [g for g in node.names if not g.startswith("_INPROC_")]
                        self.assertEqual(allowed, [], f"{path}:{node.lineno} uses global {allowed}")
                    elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name):
                        if node.func.value.id in top_names and node.func.attr in (
                            "append", "extend", "update", "clear", "pop", "setdefault", "add", "discard", "remove"
                        ):
                            self.fail(f"{path}:{node.lineno} mutates module global {node.func.value.id}.{node.func.attr}()")


if __name__ == "__main__":
    unittest.main()
