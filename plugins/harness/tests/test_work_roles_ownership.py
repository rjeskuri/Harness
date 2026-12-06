"""Public writer admission and settlement on one ticket worktree (#659)."""
from concurrent.futures import ThreadPoolExecutor
import fcntl
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
from threading import Barrier

from work_roles_support import WriterFixture
from work_support import iso_ago, pid_gone, setUpModule, tearDownModule, wait_for, write


class WriterOwnership(WriterFixture):
    def setUp(self):
        super().setUp()
        self.environment.pop("CODEX_THREAD_ID", None)
        self.environment["CLAUDE_CODE_SESSION_ID"] = "12345678-1234-4000-8000-000000000001"
        self.other_host = "87654321-1234-4000-8000-000000000002"
        self.roles_dir = Path(self.cache_path()).parents[1] / "roles"

    def invoke(self, *args, **environment):
        return subprocess.run([sys.executable, str(self.tool), "role", *args], cwd=self.repo,
                              env=dict(self.environment, **environment), capture_output=True, text=True, timeout=60)

    def start_writer(self, role="test-author", **environment):
        result = self.invoke("start", role, "--ticket", "12", "--brief-file", self.brief, "--json", **environment)
        if result.returncode == 0:
            self.addCleanup(self.kill_group, json.loads(result.stdout)["pid"])
        return result

    def started(self, result):
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return json.loads(result.stdout)

    @staticmethod
    def kill_group(pid):
        try:
            os.killpg(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    def role_records(self):
        return {path.name: path.read_bytes() for path in self.roles_dir.glob("*.json")}

    def tree_state(self):
        return (self.git(self.linked, "rev-parse", "HEAD"),
                self.git(self.linked, "status", "--porcelain", "--untracked-files=all"))

    def settle(self, run, code=0):
        result = self.invoke("wait", run["id"], "--timeout", "5", "--json")
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def test_simultaneous_starts_admit_one_writer(self):
        path = Path(write(str(Path(self.linked) / "tests/test_owned.py"), "# work in progress\n"))
        before = self.tree_state(), path.read_bytes(), Path(self.cache_path()).read_bytes()
        barrier = Barrier(2, timeout=10)

        def start(role):
            barrier.wait()
            return self.start_writer(role, MODE="sleep")

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(start, ("test-author", "coder")))
        self.assertEqual(sorted(result.returncode for result in results), [0, 1],
                         [(result.stdout, result.stderr) for result in results])
        [run] = [json.loads(result.stdout) for result in results if result.returncode == 0]
        self.assertTrue(wait_for(lambda: self.calls.exists() and self.calls.stat().st_size > 0))
        self.assertEqual(len(self.calls.read_text().splitlines()), 1)
        records = self.role_records()
        self.assertEqual(set(records), {run["id"] + ".json"})

        refused = self.start_writer(CLAUDE_CODE_SESSION_ID=self.other_host)
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
        self.assertEqual(self.role_records(), records)
        self.assertEqual((self.tree_state(), path.read_bytes(), Path(self.cache_path()).read_bytes()), before)

    def test_only_launching_host_can_settle_completed_writer(self):
        relpath, content = "tests/test_owned.py", "# a test-author's change\n"
        run = self.started(self.start_writer(MODE="orphan", EDITS=json.dumps({relpath: content})))
        record = self.roles_dir / (run["id"] + ".json")
        self.assertTrue(wait_for(lambda: json.loads(record.read_text()).get("outcome") == "ok"))
        before, kept = self.tree_state(), record.read_bytes()
        path = Path(self.linked) / relpath
        with self.subTest(action="start before successful settlement"):
            records = self.role_records()
            blocked = self.start_writer()
            self.assertEqual(blocked.returncode, 1, blocked.stdout + blocked.stderr)
            self.assertEqual(self.role_records(), records)
        with self.subTest(action="wait from another host"):
            foreign = self.invoke("wait", run["id"], "--timeout", "5", "--json",
                                  CLAUDE_CODE_SESSION_ID=self.other_host)
            self.assertEqual(self.tree_state(), before, foreign.stdout + foreign.stderr)
            self.assertEqual(foreign.returncode, 1, foreign.stdout + foreign.stderr)
            self.assertEqual(record.read_bytes(), kept)
            self.assertEqual(path.read_text(), content)

        settled = self.settle(run)
        self.assertEqual(settled["outcome"], "ok")
        with self.calls.with_suffix(".child").open("rb") as descendant:
            fcntl.flock(descendant, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.assertEqual(settled["commit"], self.git(self.linked, "rev-parse", "HEAD"))
        self.assertEqual(self.git(self.linked, "log", "-1", "--format=%P"), before[0])
        self.assertEqual(self.tree_state()[1], "")
        next_run = self.started(self.start_writer())
        self.assertIsNone(self.settle(next_run)["commit"])

    def test_other_host_cannot_stop_active_writer(self):
        run = self.started(self.start_writer(MODE="sleep"))
        self.assertTrue(wait_for(lambda: self.calls.exists() and self.calls.stat().st_size > 0))
        records, tree = self.role_records(), self.tree_state()
        result = self.invoke("stop", run["id"], "--json", CLAUDE_CODE_SESSION_ID=self.other_host)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual((self.role_records(), self.tree_state()), (records, tree))
        with self.calls.with_suffix(".child").open("rb") as descendant:
            with self.assertRaises(BlockingIOError):
                fcntl.flock(descendant, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_active_dispatch_admits_only_its_own_host(self):
        bg_id = self.environment["CLAUDE_CODE_SESSION_ID"][:8]
        self.environment["FAKECLAUDE_AGENTS"] = json.dumps([{"id": bg_id, "state": "working"}])
        dispatch = self.write_run(12, venue="bg", bg_id=bg_id, branch="t/12-role", worktree=self.linked)
        record = Path(self.runs_dir()) / (dispatch["id"] + ".json")
        before = record.read_bytes(), self.tree_state()

        with self.subTest(host="unrelated"):
            blocked = self.start_writer(CLAUDE_CODE_SESSION_ID=self.other_host)
            self.assertEqual(blocked.returncode, 1, blocked.stdout + blocked.stderr)
            self.assertEqual(self.role_records(), {})
            self.assertFalse(self.calls.exists())
            self.assertEqual((record.read_bytes(), self.tree_state()), before)

        run = self.started(self.start_writer())
        self.assertIsNone(self.settle(run)["commit"])
        self.assertEqual((record.read_bytes(), self.tree_state()), before)

    def test_stop_or_failure_keeps_ownership_while_descendant_survives(self):
        for action in ("stop", "wait"):
            with self.subTest(action=action):
                if action == "wait":
                    self.setUp()
                run = self.started(self.start_writer(MODE="sleep"))
                self.assertTrue(wait_for(lambda: self.calls.exists() and self.calls.stat().st_size > 0))
                descendant = self.calls.with_suffix(".child").open("rb")
                self.addCleanup(descendant.close)

                def descendant_exited():
                    try:
                        fcntl.flock(descendant, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        return False
                    return True

                os.kill(run["pid"], signal.SIGKILL)  # Only the fixture supervisor dies here.
                self.assertTrue(wait_for(lambda: pid_gone(run["pid"])))
                self.assertFalse(descendant_exited())
                options = ("--timeout", "0") if action == "wait" else ()
                result = self.invoke(action, run["id"], *options, "--json")
                self.assertNotIn("Traceback", result.stderr)
                if not descendant_exited():
                    kept = self.role_records()
                    blocked = self.start_writer()
                    self.assertEqual(blocked.returncode, 1, blocked.stdout + blocked.stderr)
                    self.assertEqual(self.role_records(), kept)

                self.kill_group(run["pid"])
                self.assertTrue(wait_for(descendant_exited))
                self.invoke("stop", run["id"], "--json")
                next_run = self.started(self.start_writer())
                self.assertEqual(self.settle(next_run)["outcome"], "ok")

    def test_uncertain_dispatch_or_unreadable_role_remains_reserved(self):
        for evidence in ("missing dispatch pid", "unreadable role record"):
            with self.subTest(evidence=evidence):
                if evidence == "unreadable role record":
                    self.setUp()
                    self.roles_dir.mkdir(parents=True, exist_ok=True)
                    record = Path(write(str(self.roles_dir / "20261204120000-12-coder-fixture.json"), "{\n"))
                else:
                    dispatch = self.write_run(12, venue="codex", driver="codex", worktree=self.linked,
                                              branch="t/12-role", started_at=iso_ago(hours=1),
                                              dispatch_pid=self.dead_pid())
                    record = Path(self.runs_dir()) / (dispatch["id"] + ".json")
                dirty = Path(write(str(Path(self.linked) / "tests/test_owned.py"), "# preserve me\n"))
                kept = record.read_bytes(), dirty.read_bytes(), self.tree_state(), self.role_records()
                result = self.start_writer()
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertEqual((record.read_bytes(), dirty.read_bytes(), self.tree_state(), self.role_records()),
                                 kept)
                self.assertFalse(self.calls.exists())

                if evidence == "missing dispatch pid":
                    dispatch["pid"] = dispatch["dispatch_pid"]  # the recorded process is known to have exited
                    record.write_text(json.dumps(dispatch))
                else:
                    record.unlink()
                next_run = self.started(self.start_writer(MODE="error"))
                self.assertEqual(self.settle(next_run, code=1)["outcome"], "failed")
                self.assertEqual((dirty.read_bytes(), self.tree_state()), kept[1:3])
                retry = self.started(self.start_writer())
                self.assertEqual(self.settle(retry)["outcome"], "ok")
