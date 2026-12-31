"""Tests for `harness-manager open` (and bare `harness-manager`), `harness-manager watch N`, and the `manager` agent
(ticket #916).

    python3 -m unittest discover -s plugins/harness/tests -p test_manager_open.py -v

The fixtures of the list are in manager_support.py. Here are a fake `cmux` that records every call's argv to a log
and exits with a chosen code, a fake native `claude` that answers `agents` from FAKECLAUDE_AGENTS and logs every
other invocation (with argv, cwd, pid and resolved binary path), and a decoy `cmux-cli-shims/claude` earlier on PATH
to verify `watch` resolves the native Claude executable.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from manager_support import (  # noqa: E402
    MANAGER, NOW, ManagerTest, ago, answered, asking, chat, numbered, ready, setUpModule, task, tearDownModule)
from work_support import BINS, executable, read_text, write  # noqa: E402

__all__ = ["setUpModule", "tearDownModule"]

PLUGIN = Path(HERE).parent
MANAGER_AGENT = PLUGIN / "agents" / "manager.md"
DEADLINE = 30

FAKE_CMUX = """#!{python} -IS
import json, os, sys
log = os.environ.get("FAKECMUX_LOG")
if log:
    with open(log, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(sys.argv[1:]) + "\\n")
err = os.environ.get("FAKECMUX_STDERR")
if err:
    sys.stderr.write(err + "\\n")
sys.exit(int(os.environ.get("FAKECMUX_EXIT", "0")))
"""

FAKE_OPEN_CLAUDE = """#!{python} -IS
import json, os, sys
argv = sys.argv[1:]
if argv[:1] == ["agents"]:
    sys.stdout.write(os.environ.get("FAKECLAUDE_AGENTS", "[]"))
    sys.exit(0)
log = os.environ.get("FAKECLAUDE_OPEN_LOG")
if log:
    entry = {{"argv": argv, "cwd": os.getcwd(), "pid": os.getpid(), "bin": os.path.realpath(sys.argv[0])}}
    with open(log, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\\n")
sys.exit(int(os.environ.get("FAKECLAUDE_OPEN_EXIT", "0")))
"""

FAKE_CMUX_SHIM_CLAUDE = """#!{python} -IS
import os, sys
if sys.argv[1:2] == ["agents"]:
    sys.stdout.write(os.environ.get("FAKECLAUDE_AGENTS", "[]"))
    sys.exit(0)
sys.stderr.write("cmux shim must not be used by harness-manager watch\\n")
sys.exit(99)
"""


def fake_cmux_dir():
    folder = os.path.join(BINS["root"], "cmuxbin")
    path = os.path.join(folder, "cmux")
    if not os.path.exists(path):
        executable(path, FAKE_CMUX.format(python=sys.executable))
    return folder


def fake_native_claude():
    folder = os.path.join(BINS["root"], "openclaudebin")
    path = os.path.join(folder, "claude")
    if not os.path.exists(path):
        executable(path, FAKE_OPEN_CLAUDE.format(python=sys.executable))
    return folder, path


def fake_cmux_shim_dir():
    folder = os.path.join(BINS["root"], "cmux-cli-shims")
    path = os.path.join(folder, "claude")
    if not os.path.exists(path):
        executable(path, FAKE_CMUX_SHIM_CLAUDE.format(python=sys.executable))
    return folder


def opt_value(argv, flag):
    """Value of `--flag VALUE` or `--flag=VALUE` in `argv`, or None."""
    for i, arg in enumerate(argv):
        if arg == flag and i + 1 < len(argv):
            return argv[i + 1]
        if arg.startswith(flag + "="):
            return arg.split("=", 1)[1]
    return None


def parse_frontmatter(text):
    """Simple key: value parser for YAML frontmatter between leading --- markers."""
    lines = text.splitlines()
    if len(lines) < 3 or lines[0].strip() != "---":
        return {}
    out = {}
    for line in lines[1:]:
        if line.strip() == "---":
            break
        if ":" in line:
            key, _, val = line.partition(":")
            out[key.strip()] = val.strip()
    return out


class ManagerOpen(ManagerTest):
    def setUp(self):
        super().setUp()
        self.cmux_dir = fake_cmux_dir()
        self.claude_dir, self.native_claude = fake_native_claude()
        self.shim_dir = fake_cmux_shim_dir()
        self.cmux_log = os.path.join(self.tmp, "cmux.calls")
        self.claude_open_log = os.path.join(self.tmp, "claude-open.calls")
        self.claude = self.native_claude

    def open_env(self, *, now=NOW, cmux_on_path=True, shim_first=False, set_harness_claude=True, extra=None,
                 unset=()):
        env = self.at(now)
        for key in ("CLAUDECODE", "CMUX_WORKSPACE_ID", "CMUX_SURFACE_ID", "HARNESS_CLAUDE", *unset):
            env.pop(key, None)
        path_parts = []
        if cmux_on_path:
            path_parts.append(self.cmux_dir)
        if shim_first:
            path_parts.append(self.shim_dir)
        path_parts.append(self.claude_dir)
        path_parts.append(env["PATH"])
        env["PATH"] = os.pathsep.join(path_parts)
        env["FAKECMUX_LOG"] = self.cmux_log
        env["FAKECLAUDE_OPEN_LOG"] = self.claude_open_log
        if set_harness_claude:
            env["HARNESS_CLAUDE"] = self.native_claude
        if extra:
            env.update(extra)
        return env

    def run_proc(self, *args, cwd=None, **env_kw):
        """Run `harness-manager` in a real subprocess (safe when `open` calls os.execv); return (CompletedProcess, pid)."""
        env = self.open_env(**env_kw)
        p = subprocess.Popen(
            [sys.executable, MANAGER, *args],
            cwd=cwd or self.elsewhere,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        pid = p.pid
        try:
            stdout, stderr = p.communicate(timeout=DEADLINE)
        except subprocess.TimeoutExpired:
            p.kill()
            p.communicate()
            self.fail(f"harness-manager {' '.join(args)} timed out")
        res = subprocess.CompletedProcess(p.args, p.returncode, stdout, stderr)
        self.assertNotIn("Traceback", res.stderr)
        return res, pid

    def cmux_calls(self):
        if not os.path.isfile(self.cmux_log):
            return []
        return [json.loads(line) for line in read_text(self.cmux_log).splitlines() if line.strip()]

    def open_claude_calls(self):
        if not os.path.isfile(self.claude_open_log):
            return []
        return [json.loads(line) for line in read_text(self.claude_open_log).splitlines() if line.strip()]

    def clear_logs(self):
        for path in (self.cmux_log, self.claude_open_log):
            with contextlib.suppress(FileNotFoundError):
                os.unlink(path)

    def start_watch_pane(self, workspace, marker="Read the dates"):
        """Start a real `harness-manager list --watch` in `workspace` and wait until it has drawn `marker`."""
        folder = tempfile.mkdtemp(prefix="watch-", dir=self.tmp)
        out_path = os.path.join(folder, "out")
        err_path = os.path.join(folder, "err")
        env = self.open_env(extra={"CMUX_WORKSPACE_ID": workspace, "HARNESS_MANAGER_WAITS": "0.05,60"})
        with open(out_path, "w", encoding="utf-8") as out, open(err_path, "w", encoding="utf-8") as err:
            proc = subprocess.Popen(
                [sys.executable, MANAGER, "list", "--watch"],
                cwd=self.elsewhere,
                env=env,
                stdin=subprocess.PIPE,
                stdout=out,
                stderr=err,
            )

        def stop():
            if proc.poll() is None:
                proc.kill()
            proc.wait()
            with contextlib.suppress(OSError):
                proc.stdin.close()

        self.addCleanup(stop)
        limit = time.monotonic() + DEADLINE
        while time.monotonic() < limit:
            if marker in read_text(out_path):
                return proc, stop
            if proc.poll() is not None:
                self.fail(f"list --watch exited early ({proc.returncode}): {read_text(err_path)}{read_text(out_path)}")
            time.sleep(0.03)
        self.fail(f"list --watch never drew {marker!r}: {read_text(err_path)}{read_text(out_path)}")

    def assertWatchSplit(self, argv, workspace, surface=None):
        self.assertEqual(argv[:2], ["new-split", "right"], argv)
        self.assertEqual(opt_value(argv, "--workspace"), workspace, argv)
        self.assertEqual(opt_value(argv, "--focus"), "false", argv)
        if surface is not None:
            self.assertEqual(opt_value(argv, "--surface"), surface, argv)
        else:
            self.assertIsNone(opt_value(argv, "--surface"), argv)
        cmd = opt_value(argv, "--command")
        self.assertIsNotNone(cmd, argv)
        self.assertTrue(cmd.rstrip().endswith("list --watch"), cmd)
        tokens = shlex.split(cmd)
        self.assertEqual(tokens[-2:], ["list", "--watch"], cmd)
        manager_real = os.path.realpath(MANAGER)
        self.assertTrue(
            any(os.path.isabs(tok) and os.path.realpath(tok) == manager_real for tok in tokens[:-2]),
            f"split command must name harness-manager by full path, got: {cmd!r}",
        )

    def test_open_puts_the_list_beside_the_chat(self):
        self.github("alpha", [asking(7, title="Read the dates")])

        # 1) Explicit `harness-manager open` with workspace + surface + HARNESS_CLAUDE, from alpha's folder.
        res, pid = self.run_proc(
            "open",
            cwd=self.projects["alpha"],
            extra={"CMUX_WORKSPACE_ID": "w1", "CMUX_SURFACE_ID": "s1"},
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        calls = self.cmux_calls()
        self.assertEqual(len(calls), 1, calls)
        self.assertWatchSplit(calls[0], "w1", "s1")
        claude_calls = self.open_claude_calls()
        self.assertEqual(len(claude_calls), 1, claude_calls)
        self.assertEqual(claude_calls[0]["argv"], ["--agent", "harness:manager"])
        self.assertEqual(os.path.realpath(claude_calls[0]["cwd"]), os.path.realpath(self.projects["alpha"]))
        self.assertEqual(claude_calls[0]["pid"], pid, "open should replace its own process with claude")

        # 2) Bare `harness-manager` (no subcommand), without CMUX_SURFACE_ID and with claude found on PATH.
        self.clear_logs()
        res, pid = self.run_proc(
            cwd=self.elsewhere,
            set_harness_claude=False,
            extra={"CMUX_WORKSPACE_ID": "w1"},
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        calls = self.cmux_calls()
        self.assertEqual(len(calls), 1, calls)
        self.assertWatchSplit(calls[0], "w1", surface=None)
        claude_calls = self.open_claude_calls()
        self.assertEqual(len(claude_calls), 1, claude_calls)
        self.assertEqual(claude_calls[0]["argv"], ["--agent", "harness:manager"])
        self.assertEqual(os.path.realpath(claude_calls[0]["cwd"]), os.path.realpath(self.elsewhere))
        self.assertEqual(claude_calls[0]["pid"], pid)

        # 3) While `list --watch` runs in workspace w1, a second `open` in w1 asks for no split,
        #    while an `open` in a different workspace w2 still opens its split.
        self.clear_logs()
        _proc, stop_watch = self.start_watch_pane("w1")
        res, _ = self.run_proc("open", extra={"CMUX_WORKSPACE_ID": "w1", "CMUX_SURFACE_ID": "s1"})
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(self.cmux_calls(), [], "second open in same workspace must not open another split")
        self.assertEqual([c["argv"] for c in self.open_claude_calls()], [["--agent", "harness:manager"]])

        self.clear_logs()
        res, _ = self.run_proc("open", extra={"CMUX_WORKSPACE_ID": "w2", "CMUX_SURFACE_ID": "s2"})
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        calls = self.cmux_calls()
        self.assertEqual(len(calls), 1, "open in another workspace must still open a split")
        self.assertWatchSplit(calls[0], "w2", "s2")
        self.assertEqual([c["argv"] for c in self.open_claude_calls()], [["--agent", "harness:manager"]])

        # 4) Once `list --watch` in w1 exits, `open` in w1 opens a split again (lock released, not a stale file).
        stop_watch()
        self.clear_logs()
        res, _ = self.run_proc("open", extra={"CMUX_WORKSPACE_ID": "w1", "CMUX_SURFACE_ID": "s1"})
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        calls = self.cmux_calls()
        self.assertEqual(len(calls), 1, "open after list --watch exited should open a new split")
        self.assertWatchSplit(calls[0], "w1", "s1")
        self.assertEqual([c["argv"] for c in self.open_claude_calls()], [["--agent", "harness:manager"]])

    def test_open_without_cmux_says_how(self):
        # 1) Outside cmux (no CMUX_* variables), both `open` and bare `harness-manager`.
        for argv in (("open",), ()):
            with self.subTest(outside_cmux=argv):
                self.clear_logs()
                res, _ = self.run_proc(*argv)
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                self.assertEqual(self.cmux_calls(), [], "must not call cmux outside cmux")
                lines = [ln for ln in (res.stdout + res.stderr).splitlines() if ln.strip()]
                self.assertEqual(len(lines), 1, f"expected one-line hint, got: {lines!r}")
                self.assertIn("harness-manager list --watch", lines[0])
                self.assertEqual([c["argv"] for c in self.open_claude_calls()], [["--agent", "harness:manager"]])

        # 2) Inside cmux, when cmux exits 1.
        with self.subTest("cmux exits 1"):
            self.clear_logs()
            res, _ = self.run_proc(
                "open",
                extra={"CMUX_WORKSPACE_ID": "w1", "CMUX_SURFACE_ID": "s1", "FAKECMUX_EXIT": "1"},
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertEqual(len(self.cmux_calls()), 1)
            lines = [ln for ln in (res.stdout + res.stderr).splitlines() if ln.strip()]
            self.assertEqual(len(lines), 1, f"expected one-line hint, got: {lines!r}")
            self.assertIn("harness-manager list --watch", lines[0])
            self.assertEqual([c["argv"] for c in self.open_claude_calls()], [["--agent", "harness:manager"]])

        # 3) Inside cmux, when cmux is missing from PATH.
        with self.subTest("cmux missing"):
            self.clear_logs()
            res, _ = self.run_proc(
                "open",
                cmux_on_path=False,
                extra={"CMUX_WORKSPACE_ID": "w1", "CMUX_SURFACE_ID": "s1"},
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            lines = [ln for ln in (res.stdout + res.stderr).splitlines() if ln.strip()]
            self.assertEqual(len(lines), 1, f"expected one-line hint, got: {lines!r}")
            self.assertIn("harness-manager list --watch", lines[0])
            self.assertEqual([c["argv"] for c in self.open_claude_calls()], [["--agent", "harness:manager"]])

    def test_open_is_refused_inside_a_session(self):
        for argv in (("open",), ()):
            with self.subTest(argv=argv):
                self.clear_logs()
                res, _ = self.run_proc(
                    *argv,
                    extra={"CLAUDECODE": "1", "CMUX_WORKSPACE_ID": "w1", "CMUX_SURFACE_ID": "s1"},
                )
                self.assertOneLineError(res)
                self.assertEqual(res.stdout, "")
                self.assertNotIn("invalid choice", res.stderr)
                self.assertNotIn("required", res.stderr)
                self.assertEqual(self.cmux_calls(), [], "must not open a split inside a Claude session")
                self.assertEqual(self.open_claude_calls(), [], "must not start claude inside a Claude session")

        # Control: without CLAUDECODE, `open` is accepted and starts claude.
        with self.subTest("control without CLAUDECODE"):
            self.clear_logs()
            res, _ = self.run_proc("open", extra={"CMUX_WORKSPACE_ID": "w1", "CMUX_SURFACE_ID": "s1"})
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertEqual([c["argv"] for c in self.open_claude_calls()], [["--agent", "harness:manager"]])

    def test_watch_opens_the_right_split(self):
        self.github("alpha", [
            task(21, "in-progress", title="Split the importer"),
            task(22, "in-progress", title="Fix the parser"),
            task(23, "in-progress", title="Read the rows"),
            ready(30, title="Next ticket"),
            asking(7, title="Open question"),
        ])
        self.github("beta", [
            task(5, "in-progress", title="Count the cells"),
            task(6, "in-progress", title="Sort the sheets"),
        ])
        bg_run = self.run_of("alpha", 21, ago(minutes=40))
        waiting_run = self.run_of("alpha", 22, ago(minutes=30))
        codex_log = write(os.path.join(self.tmp, "logs", "codex-23.log"), "codex output\n")
        self.run_of("alpha", 23, ago(minutes=1), driver="codex", venue="codex", pid=os.getpid(), bg_id=None,
                    log=codex_log)
        gemini_log = write(os.path.join(self.tmp, "logs", "gemini-5.log"), "gemini output\n")
        self.run_of("beta", 5, ago(minutes=1), driver="gemini", venue="gemini", pid=os.getpid(), bg_id=None,
                    log=gemini_log)
        headless_log = write(os.path.join(self.tmp, "logs", "headless-6.log"), "headless output\n")
        self.run_of("beta", 6, ago(minutes=1), venue="headless", pid=os.getpid(), bg_id=None, log=headless_log)
        self.ended_run("alpha", 31, 2)
        self.transcript("c0000002", *answered("1", ago(minutes=10), "Keep both files?"))
        self.sessions(
            self.session_of(bg_run, "working"),
            self.session_of(waiting_run, "blocked"),
            chat("c0000001", "working", self.projects["alpha"], "Look at the logs"),
            chat("c0000002", "blocked", self.projects["beta"], "Sort the papers"),
        )

        # List assigns numbers and suggests `harness-manager watch N` instead of `claude attach <id>`.
        data = self.listing()
        text = self.ok("list")
        self.assertNotIn("claude attach", text)
        by_id = {row["id"]: row for row in numbered(data)}
        wait_chat_id = next(key for key in by_id if key.startswith("chat:c0000002"))
        for key in ("ticket:alpha#22", wait_chat_id):
            row = by_id[key]
            self.assertEqual(row["command"], f"harness-manager watch {row['number']}")
            self.assertIn(f"harness-manager watch {row['number']}", text)

        native_real = os.path.realpath(self.native_claude)

        def assert_attach_cmd(cmd, expected_id):
            tokens = shlex.split(cmd)
            self.assertEqual(tokens[-2:], ["attach", expected_id], cmd)
            bin_tok = tokens[-3]
            self.assertNotIn("cmux-cli-shims", bin_tok, f"watch must use native claude, not cmux shim: {cmd!r}")
            self.assertEqual(os.path.realpath(bin_tok), native_real, cmd)

        def assert_tail_cmd(cmd, expected_log):
            tokens = shlex.split(cmd)
            self.assertTrue(any(os.path.basename(tok) == "tail" for tok in tokens), cmd)
            self.assertTrue(
                any(re.match(r"^-[A-Za-z]*[fF]|^--follow", tok) for tok in tokens),
                f"log watch command must follow as it grows: {cmd!r}",
            )
            self.assertTrue(
                any(tok == expected_log or os.path.realpath(tok) == os.path.realpath(expected_log) for tok in tokens),
                f"log watch command must target {expected_log!r}, got: {cmd!r}",
            )

        # 1) Running Claude background session: resolves native claude even when cmux-cli-shims is earlier on PATH.
        with self.subTest("running claude bg skips cmux shim"):
            self.clear_logs()
            res, _ = self.run_proc(
                "watch",
                str(by_id["ticket:alpha#21"]["number"]),
                shim_first=True,
                set_harness_claude=False,
                extra={"CMUX_WORKSPACE_ID": "w1", "CMUX_SURFACE_ID": "s1"},
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            calls = self.cmux_calls()
            self.assertEqual(len(calls), 1, calls)
            self.assertEqual(calls[0][:2], ["new-split", "right"])
            self.assertEqual(opt_value(calls[0], "--workspace"), "w1")
            self.assertEqual(opt_value(calls[0], "--surface"), "s1")
            assert_attach_cmd(opt_value(calls[0], "--command"), bg_run["bg_id"])

        # 2) Waiting Claude run, running Claude chat, waiting Claude chat (with timestamped id).
        for label, key, expected_id in (
            ("waiting claude run", "ticket:alpha#22", waiting_run["bg_id"]),
            ("running claude chat", "chat:c0000001", "c0000001"),
            ("waiting claude chat", wait_chat_id, "c0000002"),
        ):
            with self.subTest(label):
                self.clear_logs()
                res, _ = self.run_proc(
                    "watch",
                    str(by_id[key]["number"]),
                    extra={"CMUX_WORKSPACE_ID": "w1", "CMUX_SURFACE_ID": "s1"},
                )
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                calls = self.cmux_calls()
                self.assertEqual(len(calls), 1, calls)
                self.assertEqual(calls[0][:2], ["new-split", "right"])
                self.assertEqual(opt_value(calls[0], "--workspace"), "w1")
                assert_attach_cmd(opt_value(calls[0], "--command"), expected_id)

        # 3) Codex, Gemini and headless runs follow their log files.
        for label, key, log_path in (
            ("codex run", "ticket:alpha#23", codex_log),
            ("gemini run", "ticket:beta#5", gemini_log),
            ("headless run", "ticket:beta#6", headless_log),
        ):
            with self.subTest(label):
                self.clear_logs()
                res, _ = self.run_proc(
                    "watch",
                    str(by_id[key]["number"]),
                    extra={"CMUX_WORKSPACE_ID": "w1", "CMUX_SURFACE_ID": "s1"},
                )
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                calls = self.cmux_calls()
                self.assertEqual(len(calls), 1, calls)
                self.assertEqual(calls[0][:2], ["new-split", "right"])
                self.assertEqual(opt_value(calls[0], "--workspace"), "w1")
                assert_tail_cmd(opt_value(calls[0], "--command"), log_path)

        # 4) Non-watchable numbers: Next ticket, Done run, Needs-you question, unknown number.
        question_id = next(key for key in by_id if key.startswith("question:alpha#7"))
        for label, number in (
            ("ticket under Next", by_id["ticket:alpha#30"]["number"]),
            ("ended run under Done", by_id["done:alpha#31"]["number"]),
            ("question under Needs you", by_id[question_id]["number"]),
            ("unknown number", 999),
        ):
            with self.subTest(refused=label):
                self.clear_logs()
                res, _ = self.run_proc(
                    "watch",
                    str(number),
                    extra={"CMUX_WORKSPACE_ID": "w1", "CMUX_SURFACE_ID": "s1"},
                )
                self.assertOneLineError(res)
                self.assertEqual(res.stdout, "")
                self.assertEqual(self.cmux_calls(), [])

        # 5) Outside cmux: exits 1, one line, prints the command to type instead.
        for label, key, expected_parts in (
            ("claude outside cmux", "ticket:alpha#21", ("attach", bg_run["bg_id"])),
            ("codex outside cmux", "ticket:alpha#23", ("tail", codex_log)),
        ):
            with self.subTest(label):
                self.clear_logs()
                res, _ = self.run_proc("watch", str(by_id[key]["number"]))
                self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
                self.assertEqual(self.cmux_calls(), [])
                combined = [ln for ln in (res.stdout + res.stderr).splitlines() if ln.strip()]
                self.assertEqual(len(combined), 1, combined)
                for part in expected_parts:
                    self.assertIn(part, combined[0])

        # 6) When cmux fails: exits 1 and still prints the command to type instead.
        with self.subTest("cmux fails"):
            self.clear_logs()
            res, _ = self.run_proc(
                "watch",
                str(by_id["ticket:alpha#21"]["number"]),
                extra={"CMUX_WORKSPACE_ID": "w1", "CMUX_SURFACE_ID": "s1", "FAKECMUX_EXIT": "1"},
            )
            self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
            combined = [ln for ln in (res.stdout + res.stderr).splitlines() if ln.strip()]
            self.assertEqual(len(combined), 1, combined)
            self.assertIn("attach", combined[0])
            self.assertIn(bg_run["bg_id"], combined[0])

    def test_manager_agent_has_only_bash_tool(self):
        self.assertTrue(MANAGER_AGENT.is_file(), f"missing agent definition: {MANAGER_AGENT}")
        meta = parse_frontmatter(MANAGER_AGENT.read_text(encoding="utf-8"))
        self.assertEqual(meta.get("name"), "manager", meta)
        tools = [tok.strip() for tok in meta.get("tools", "").split(",") if tok.strip()]
        self.assertEqual(tools, ["Bash"], f"manager agent must allow only Bash, got: {meta!r}")
        self.assertEqual(meta.get("model"), "opus", meta)


if __name__ == "__main__":
    unittest.main()
