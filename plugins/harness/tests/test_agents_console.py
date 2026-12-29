"""Tests for unified 3-CLI agent fleet console (harness-agents)."""
from __future__ import annotations

import datetime as dt
import json
import os
import signal
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent
PLUGIN = TESTS.parent
TOOL = PLUGIN / "bin" / "harness-agents"


def make_exec(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


class HarnessAgentsConsoleTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="harness-agents-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.fake_claude = make_exec(
            self.root / "bin" / "claude",
            f"#!{sys.executable}\n"
            "import json, sys\n"
            "if sys.argv[1:3] == ['agents', '--json']:\n"
            "    print(json.dumps([\n"
            "        {'id': 'bg111111', 'name': 'Harness #12 Fix', 'kind': 'background', 'state': 'working', 'cwd': '/Users/test/Projects/Harness'},\n"
            "        {'id': 'in222222', 'name': 'interactive', 'kind': 'interactive', 'state': 'waiting', 'cwd': '/Users/test/Projects/App'}\n"
            "    ]))\n"
            "    sys.exit(0)\n"
            "sys.exit(1)\n",
        )

    def run_tool(self, *args, **extra_env):
        env = {
            "HOME": str(self.home),
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HARNESS_CLAUDE": str(self.fake_claude),
            "HARNESS_AGENTS_NO_PS": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        env.update(extra_env)
        res = subprocess.run(
            [sys.executable, str(TOOL), *args],
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        self.assertNotIn("Traceback", res.stderr, res.stderr)
        return res

    def test_combines_claude_codex_gemini_workers_and_roles_with_three_mascots(self):
        now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        runs_dir = self.home / ".claude" / "harness" / "runs"
        runs_dir.mkdir(parents=True)

        # 1. Claude bg dispatch matching bg111111 (deduplicated & enriched with ticket #12).
        (runs_dir / "repo-12-claude.json").write_text(json.dumps({
            "id": "repo-12-claude",
            "ticket": 12,
            "repo": "/Users/test/Projects/Harness",
            "venue": "bg",
            "bg_id": "bg111111",
            "model": "opus",
            "started_at": now,
            "ended_at": None,
        }), encoding="utf-8")

        # 2. Live Codex dispatch (using our own pid so pid_alive is True).
        (runs_dir / "repo-14-codex.json").write_text(json.dumps({
            "id": "repo-14-codex",
            "ticket": 14,
            "repo": "/Users/test/Projects/Harness",
            "driver": "codex",
            "venue": "codex",
            "model": "gpt-6.2-sol",
            "pid": os.getpid(),
            "started_at": now,
            "ended_at": None,
        }), encoding="utf-8")

        # 3. Live Gemini dispatch (using our own pid so pid_alive is True).
        (runs_dir / "repo-15-gemini.json").write_text(json.dumps({
            "id": "repo-15-gemini",
            "ticket": 15,
            "repo": "/Users/test/Projects/Harness",
            "driver": "gemini",
            "venue": "gemini",
            "model": "gemini-4-neon-high",
            "pid": os.getpid(),
            "started_at": now,
            "ended_at": None,
        }), encoding="utf-8")

        # 4. Live supervised Gemini reviewer role run.
        roles_dir = self.home / ".claude" / "harness" / "repos" / "abc123" / "roles"
        roles_dir.mkdir(parents=True)
        (roles_dir / "20261209-15-reviewer-aaaa.json").write_text(json.dumps({
            "id": "20261209-15-reviewer-aaaa",
            "ticket": 15,
            "role": "reviewer",
            "stage": "review",
            "driver": "gemini",
            "model": "gemini-4-neon-xhigh",
            "pid": os.getpid(),
            "cwd": "/Users/test/Projects/Harness",
            "started_at": now,
            "ended_at": None,
        }), encoding="utf-8")

        # JSON output combines all 3 CLIs and deduplicates bg111111.
        jres = self.run_tool("--json")
        self.assertEqual(jres.returncode, 0, jres.stdout + jres.stderr)
        data = json.loads(jres.stdout)
        clis = {row["cli"] for row in data["agents"]}
        self.assertEqual(clis, {"claude", "codex", "gemini"})
        # 2 Claude (bg111111 enriched with #12, in222222 waiting) + 1 Codex + 1 Gemini dispatch + 1 Gemini role = 5
        self.assertEqual(len(data["agents"]), 5, data["agents"])
        # Waiting session sorts first!
        self.assertEqual(data["agents"][0]["state"], "waiting")
        bg_rows = [r for r in data["agents"] if r["id"] == "bg111111"]
        self.assertEqual(len(bg_rows), 1)
        self.assertEqual(bg_rows[0]["ticket"], 12)

        # CLI filter works.
        gem_only = json.loads(self.run_tool("--cli", "gemini", "--json").stdout)
        self.assertTrue(all(r["cli"] == "gemini" for r in gem_only["agents"]))
        self.assertEqual(len(gem_only["agents"]), 2)

        # Text view displays all 3 mascots across the top and all 3 families in the table.
        tres = self.run_tool("--no-color")
        self.assertEqual(tres.returncode, 0, tres.stdout + tres.stderr)
        out = tres.stdout
        self.assertIn("Claude", out)
        self.assertIn("Codex", out)
        self.assertIn("Gemini", out)
        self.assertIn("▐▛███▜▌", out)
        self.assertIn("╭─◈─╮", out)
        self.assertIn("✦ ◈ ✦", out)
        self.assertIn("#12", out)
        self.assertIn("#14", out)
        self.assertIn("#15", out)
        self.assertIn("role:reviewer", out)

    def test_lists_claude_sessions_opened_by_hand(self):
        # `claude agents --json` gives a session opened by hand a `status` and a `sessionId`, never a `state` or an `id`,
        # and its `startedAt` in milliseconds (2.1.354).
        started = int((dt.datetime.now(dt.timezone.utc).timestamp() - 3 * 3600) * 1000)
        rows = [
            {"pid": 501, "cwd": "/Users/test/Projects/Harness", "kind": "interactive", "startedAt": started,
             "sessionId": "aaaa1111-0000-4000-8000-000000000001", "name": "Review", "status": "busy"},
            {"pid": 502, "cwd": "/Users/test/Projects/App", "kind": "interactive", "startedAt": started,
             "sessionId": "bbbb2222-0000-4000-8000-000000000002", "name": "Notes", "status": "idle"},
        ]
        claude = make_exec(self.root / "bin" / "claude-by-hand",
                           f"#!{sys.executable}\nprint({json.dumps(json.dumps(rows))})\n")
        data = json.loads(self.run_tool("--json", HARNESS_CLAUDE=str(claude)).stdout)
        found = {r["id"]: (r["cli"], r["kind"], r["state"], r["project"]) for r in data["agents"]}
        self.assertEqual(found, {
            "aaaa1111": ("claude", "interactive", "busy", "Harness"),
            "bbbb2222": ("claude", "interactive", "idle", "App"),
        })
        self.assertEqual(data["counts"]["by_cli"]["claude"], 2)
        self.assertEqual({r["age"] for r in data["agents"]}, {"3h ago"})

        text = self.run_tool("--no-color", HARNESS_CLAUDE=str(claude)).stdout
        self.assertNotIn("No active agents", text)
        self.assertIn("aaaa1111", text)

    def fake_processes(self, table):
        """`ps` and `lsof` stand-ins over `table`, rows of (pid, program path, arguments, folder). `ps` prints the
        columns it is asked for the way macOS does: `comm` is the whole path, cut to 16 characters unless it comes
        last, `ucomm` is the program's name and `args` is every word joined by a space, the quoting gone."""
        folder = self.root / "ps-bin"
        make_exec(folder / "ps", f"#!{sys.executable}\nimport json, sys\ntable = json.loads({json.dumps(json.dumps(table))})\n" + """
words = sys.argv[1:]
columns = []
for flag, value in zip(words, words[1:]):
    if flag.startswith("-") and flag.endswith("o"):
        columns += [c.rstrip("=") for c in value.split(",")]
for pid, program, arguments, _ in table:
    known = {"pid": str(pid), "tty": "ttys001", "etime": "05:00", "comm": program, "command": f"{program} {arguments}",
             "args": f"{program} {arguments}", "ucomm": program.rsplit("/", 1)[-1][:16]}
    print(" ".join(known[c][:16] if c == "comm" and c != columns[-1] else known[c] for c in columns))
""")
        make_exec(folder / "lsof", f"#!{sys.executable}\nimport json, sys\ntable = json.loads({json.dumps(json.dumps(table))})\n" + """
wanted = sys.argv[sys.argv.index("-p") + 1].split(",")
for pid, _, _, cwd in table:
    if str(pid) in wanted:
        print(f"p{pid}\\nfcwd\\nn{cwd}")
""")
        return {"PATH": f"{folder}{os.pathsep}{os.environ.get('PATH', '/usr/bin:/bin')}", "HARNESS_AGENTS_NO_PS": "",
                "HARNESS_CLAUDE": "/nonexistent/claude"}

    def test_lists_open_codex_and_agy_sessions_and_leaves_out_one_shot_calls(self):
        codex = "/opt/homebrew/lib/node_modules/@openai/codex/vendor/aarch64-apple-darwin/bin/codex"
        agy = "/opt/homebrew/Caskroom/antigravity-cli/1.5.25,4542227695927296/antigravity"   # what `agy` execs
        # What cmux adds to every Codex it starts: options that name an MCP server, one value with a space in it.
        cmux = ('--enable hooks -c mcp_servers.cua.command="/Users/test/Library/Application Support/cmux/cua" '
                '-c mcp_servers.cua.args=["mcp","--socket","/Users/test/Library/Application Support/cmux/s"]')
        env = self.fake_processes([
            (601, codex, cmux, "/Users/test/Projects/Harness"),
            (602, codex, f"{cmux} resume --last", "/Users/test/Projects/App"),
            (603, codex, "-m gpt-6.2-sol fix the login page and its --help text", "/Users/test/Projects/Site"),
            (604, agy, "--conversation 1f0c", "/Users/test/Projects/Harness"),
            (605, "/usr/local/bin/agy", "", "/Users/test/Projects/App"),
            (606, agy, "-i update the changelog", "/Users/test/Projects/Site"),
            (607, codex, "agents", "/Users/test/Projects/Site"),
            # One-shot calls, with and without what cmux adds, and a program with a similar name.
            (701, codex, f"{cmux} exec -C /Users/test/Projects/App -", "/Users/test/Projects/App"),
            (702, codex, "exec --json -", "/Users/test/Projects/App"),
            (703, codex, "login status", "/Users/test/Projects/App"),
            (704, codex, "mcp list", "/Users/test/Projects/App"),
            (705, codex, "--version", "/Users/test/Projects/App"),
            (706, agy, "--model gemini-4-neon-high --print hello", "/Users/test/Projects/App"),
            (707, agy, "models", "/Users/test/Projects/App"),
            (708, agy, "--output-format json -p hello", "/Users/test/Projects/App"),
            (709, agy, '--json-schema {"type": "object"} -p hello', "/Users/test/Projects/App"),
            (710, agy, "--print=hello", "/Users/test/Projects/App"),
            (711, "/Applications/CodexBar.app/Contents/MacOS/CodexBar", "", "/"),
        ])
        res = self.run_tool("--json", **env)
        self.assertEqual(res.returncode, 0, res.stderr)
        rows = json.loads(res.stdout)["agents"]
        self.assertEqual({r["id"]: (r["cli"], r["kind"], r["project"]) for r in rows}, {
            "pid:601": ("codex", "interactive", "Harness"),
            "pid:602": ("codex", "interactive", "App"),
            "pid:603": ("codex", "interactive", "Site"),
            "pid:604": ("gemini", "interactive", "Harness"),
            "pid:605": ("gemini", "interactive", "App"),
            "pid:606": ("gemini", "interactive", "Site"),
            "pid:607": ("codex", "interactive", "Site"),
        })

    def write_record(self, *parts, **fields):
        path = self.home.joinpath(".claude", "harness", *parts)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"id": path.stem, **fields}), encoding="utf-8")

    def test_a_role_run_is_listed_once(self):
        # A role run is a supervisor in an OS session of its own with the CLI as its child, and `claude agents --json`
        # lists that child, a `claude -p`, like a session opened by hand.
        supervisor = subprocess.Popen(
            [sys.executable, "-c", "import subprocess\nchild = subprocess.Popen(['sleep', '60'])\n"
                                   "print(child.pid, flush=True)\nchild.wait()"],
            stdout=subprocess.PIPE, text=True, start_new_session=True)
        self.addCleanup(supervisor.stdout.close)
        self.addCleanup(supervisor.wait)
        self.addCleanup(os.killpg, supervisor.pid, signal.SIGKILL)
        child = int(supervisor.stdout.readline())
        now = dt.datetime.now(dt.timezone.utc)
        self.write_record("repos", "abc123", "roles", "20261222-21-coder-bbbb.json", ticket=21, role="coder",
                          driver="claude", model="opus", pid=supervisor.pid, cwd="/Users/test/Projects/Harness",
                          started_at=now.strftime("%Y-%m-%dT%H:%M:%SZ"), ended_at=None)
        session = {"cwd": "/Users/test/Projects/Harness", "kind": "interactive", "name": "",
                   "startedAt": int(now.timestamp() * 1000)}
        rows = [{**session, "pid": child, "status": "busy", "sessionId": "cccc3333-0000-4000-8000-000000000003"},
                # Opened by hand in the same folder while the role runs: a session of its own, so it stays.
                {**session, "pid": os.getpid(), "status": "idle", "sessionId": "dddd4444-0000-4000-8000-000000000004"}]
        claude = make_exec(self.root / "bin" / "claude-role",
                           f"#!{sys.executable}\nprint({json.dumps(json.dumps(rows))})\n")
        data = json.loads(self.run_tool("--json", HARNESS_CLAUDE=str(claude)).stdout)
        self.assertEqual({(r["kind"], r["ticket"], r["state"]) for r in data["agents"]},
                         {("role:coder", 21, "running"), ("interactive", None, "idle")})
        self.assertEqual(len(data["agents"]), 2, data["agents"])

    def test_an_ended_run_does_not_hide_a_session_that_got_its_process_number(self):
        ended = {"started_at": "2026-12-01T00:00:00Z", "ended_at": "2026-12-01T00:10:00Z", "outcome": "ok"}
        self.write_record("runs", "repo-7-codex.json", ticket=7, driver="codex", pid=601, **ended)
        self.write_record("repos", "abc123", "roles", "20261201-8-reviewer-cccc.json", ticket=8, role="reviewer",
                          driver="gemini", pid=602, **ended)
        env = self.fake_processes([
            (601, "/opt/homebrew/bin/codex", "", "/Users/test/Projects/Harness"),
            (602, "/opt/homebrew/bin/antigravity", "", "/Users/test/Projects/App"),
        ])
        rows = json.loads(self.run_tool("--json", **env).stdout)["agents"]
        self.assertEqual({r["id"] for r in rows}, {"pid:601", "pid:602"})

    def test_help_and_empty_state(self):
        self.assertEqual(self.run_tool("--help").returncode, 0)
        res = self.run_tool("--no-color", HARNESS_CLAUDE="/nonexistent/claude")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("No active agents", res.stdout)


if __name__ == "__main__":
    unittest.main()
