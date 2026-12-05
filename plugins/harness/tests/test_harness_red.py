"""Tests for `harness-red run` under the detected unittest default (ticket #504): one process per own module, in
parallel, under a machine-wide cap (HARNESS_TEST_JOBS, default os.cpu_count()) shared through $HOME/.claude/harness/,
with HARNESS_TEST_TIMEOUT bounding each module's process from its own start.

    python3 -m unittest plugins/harness/tests/test_harness_red.py -v

Parallelism and the cap are read from what the probe modules log from inside their processes (red_own_support.py),
never from how long a run took. HOME is temporary, so the real slot pool is never touched. The headline case is in
test_red_own.py. This module is named for `bin/harness-red`, so the name rule of `harness-red files` selects it.
"""
from __future__ import annotations

import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest

from red_own_support import (GIT, RECORDER, TOOL, Probes, events, is_alive, kill_pid, max_alive, probe, starts,
                             wait_until, write)

CPUS = os.cpu_count() or 1
FAKES = None            # a folder of fake runners, written once for the module


def setUpModule():
    """`rec/<name>` records its name and arguments; `no127/python3` is not found by the shell; `nomod/python3` has no
    unittest."""
    global FAKES
    FAKES = os.path.realpath(tempfile.mkdtemp(prefix="harness-red-fakes-"))
    recorder = write(os.path.join(FAKES, "recorder.py"), RECORDER)
    scripts = {f"rec/{n}": f'exec {shlex.quote(sys.executable)} {shlex.quote(recorder)} {n} "$@"'
               for n in ("uv", "npm", "node", "python3")}
    scripts["no127/python3"] = 'echo "python3: not found" >&2\nexit 127'
    scripts["nomod/python3"] = 'echo "/usr/bin/python3: No module named unittest" >&2\nexit 1'
    for rel, body in scripts.items():
        os.chmod(write(os.path.join(FAKES, rel), f"#!/bin/sh\n{body}\n"), 0o755)


def tearDownModule():
    shutil.rmtree(FAKES, True)


def noisy(label, last="pass"):
    """A probe module that prints 200 numbered lines before it ends on `last`."""
    said = f'[print("{label} %03d end" % i, flush=True) for i in range(1, 201)]'
    return probe(last=f"{said}\n        {last}")


def failing(left, right):
    return f"self.assertEqual({left}, {right})"


def settings(jobs):
    return {".claude/settings.json": json.dumps({"env": {"HARNESS_TEST_JOBS": jobs}})}


@unittest.skipUnless(GIT, "git is not installed")
class Processes(Probes, unittest.TestCase):

    def test_each_module_runs_once_in_its_own_process_with_the_combined_commands_environment(self):
        # bravo imports a helper beside charlie, in another test folder, and a module from the inherited PYTHONPATH
        modules = {"tests/test_alpha.py": probe(),
                   "tests/test_bravo.py": probe(imports="import helper504\nimport inherited504"),
                   "pkg/tests/test_charlie.py": probe()}
        wt = self.probe_repo(modules, {"pkg/tests/helper504.py": "VALUE = 1\n"})
        outside = os.path.join(self.tmp, "outside")
        write(os.path.join(outside, "inherited504.py"), "VALUE = 2\n")
        with open(os.path.join(wt, "pkg", "tests", "helper504.py"), "a", encoding="utf-8") as fh:
            fh.write("# changed: a helper is no module to run\n")
        log = self.probe_log()
        p = self.red(wt, "run", "--worktree", wt, cwd=self.tmp, PROBE_LOG=log, PYTHONPATH=outside,
                     HARNESS_TEST_JOBS="3")
        self.assertSummary(p, "own tests: 3 files, exit 0")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        for module in modules:
            self.assertModule(p, module, "ok", others=modules)
        ran = starts(log)
        self.assertEqual(sorted(e["module"] for e in ran), ["test_alpha", "test_bravo", "test_charlie"])
        self.assertEqual(len({e["pid"] for e in ran}), 3, ran)
        self.assertEqual({(e["cwd"], e["bytecode"]) for e in ran}, {(wt, "1")})
        for _, dirs, _ in os.walk(wt):
            self.assertNotIn("__pycache__", dirs)

    def test_a_configured_command_and_the_other_detected_ones_still_run_once_with_every_file(self):
        # a HARNESS_TEST_CMD that spells the unittest default is still configured: one process for all
        wt = self.probe_repo({"tests/test_alpha.py": probe(), "tests/test_bravo.py": probe()},
                             {".claude/settings.json": json.dumps({"env": {
                                 "HARNESS_TEST_CMD": "python3 -m unittest {files}"}})})
        log = self.probe_log()
        p = self.red(wt, "run", PROBE_LOG=log, HARNESS_TEST_JOBS="4")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(len(starts(log)), 2, p.stdout)
        self.assertEqual(len({e["pid"] for e in starts(log)}), 1, starts(log))

        package = json.dumps({"scripts": {"test": "x"}})
        py, js = ["tests/test_alpha.py", "tests/test_bravo.py"], ["tests/alpha.test.js", "tests/bravo.test.js"]
        for name, main, files, argv in (
            ("uv's pytest", {"uv.lock": ""}, py, ["uv", "run", "pytest", "-q"]),
            ("pytest", {"pytest.ini": "[pytest]\n"}, py, ["python3", "-m", "pytest", "-q"]),
            ("npm", {"package.json": package}, js, ["npm", "test", "--"]),
            ("node", {}, js, ["node", "--test"]),
        ):
            with self.subTest(name):
                wt = self.probe_repo({f: "# a test\n" for f in files}, main)
                path = os.pathsep.join([os.path.join(FAKES, "rec"), self.env["PATH"]])
                p = self.red(wt, "run", PATH=path, RECORD_ARGV=self.argv_log, HARNESS_TEST_JOBS="4")
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                self.assertEqual([c["argv"] for c in self.invocations()], [argv + files], p.stdout)

    def test_check_still_runs_the_new_tests_in_one_process(self):
        wt = self.probe_repo({"tests/test_alpha.py": probe(), "tests/test_bravo.py": probe(last=failing(2 + 3, 6))})
        log = self.probe_log()
        p = self.red(wt, "check", "--json", PROBE_LOG=log, HARNESS_TEST_JOBS="4")
        summary = f"exit {p.returncode}"                 # the child's output would read as this run's own failure
        self.assertEqual(p.returncode, 0, summary)
        self.assertEqual(len(starts(log)), 2, summary)
        self.assertEqual(len({e["pid"] for e in starts(log)}), 1, summary)

    def test_a_python_that_cannot_start_is_still_refused(self):
        wt = self.probe_repo({"tests/test_alpha.py": probe(), "tests/test_bravo.py": probe()})
        for fake in ("no127", "nomod"):
            with self.subTest(fake):
                p = self.red(wt, "run", PATH=os.pathsep.join([os.path.join(FAKES, fake), self.env["PATH"]]),
                             HARNESS_TEST_JOBS="2")
                self.assertOneLineError(p, "could not start", "set HARNESS_TEST_CMD")
                self.assertNotIn("own tests:", p.stdout)


@unittest.skipUnless(GIT, "git is not installed")
class Results(Probes, unittest.TestCase):

    def test_every_module_is_reported_any_failure_fails_the_run_and_the_failures_stay_visible(self):
        alpha, bravo, charlie = "tests/test_alpha.py", "tests/test_bravo.py", "tests/test_charlie.py"
        for name, modules, bad, shown, hidden in (
            ("the first fails; later passing modules print a lot",
             {alpha: noisy("early", last=failing(2 + 3, 6)), bravo: noisy("quiet"), charlie: noisy("calm")},
             {alpha}, ["AssertionError: 5 != 6"], ["early 001 end"]),
            ("two fail, one on a missing import, the other after much output; the passing one is first",
             {alpha: probe(), bravo: noisy("early", last=failing(3 + 4, 8)),
              charlie: probe(imports="import absent_module_504")},
             {bravo, charlie}, ["AssertionError: 7 != 8", "absent_module_504"], ["early 001 end"]),
            ("a module killed by a signal beside a passing one",
             {alpha: probe(), bravo: probe(imports="import signal",
                                           last="os.kill(os.getpid(), signal.SIGKILL)")},
             {bravo}, [], []),
            ("all pass", {alpha: probe(), bravo: probe(), charlie: probe()}, set(), [], []),
        ):
            with self.subTest(name):
                wt = self.probe_repo(modules)
                p = self.red(wt, "run", PROBE_LOG=self.probe_log(), HARNESS_TEST_JOBS="3")
                summary = "\n".join(p.stdout.splitlines()[:2])    # not the children's output (see test_red_own)
                self.assertEqual(p.returncode, 1 if bad else 0, summary)
                self.assertNotIn("Traceback", p.stderr)
                self.assertSummary(p, rf"own tests: {len(modules)} files, exit {'-?[1-9][0-9]*' if bad else '0'}")
                for module in modules:
                    self.assertModule(p, module, "failed" if module in bad else "ok", others=modules)
                for text in shown:
                    self.assertTrue(text in p.stdout, f"the failure {text.split(':')[0]!r} is not shown")
                for text in hidden:                              # a tail, not the whole output
                    self.assertFalse(text in p.stdout, f"{text!r}: more than the tail of a failing module is printed")

    def test_a_module_without_tests_does_not_fail_a_run_that_ran_others(self):
        empty = ["tests/test_alpha.py", "tests/test_charlie.py"]
        modules = {empty[0]: "# no tests\n", "tests/test_bravo.py": probe(), empty[1]: "# no tests\n"}
        wt = self.probe_repo(modules)
        p = self.red(wt, "run", PROBE_LOG=self.probe_log(), HARNESS_TEST_JOBS="1")
        self.assertEqual(p.returncode, 0, "\n".join(p.stdout.splitlines()[:2]))
        self.assertSummary(p, "own tests: 3 files, exit 0")
        self.assertModule(p, "tests/test_bravo.py", "ok", others=modules)
        for module in empty:
            self.assertModule(p, module, "not failed", others=modules)

    @unittest.skipUnless(sys.version_info >= (3, 12), "unittest reports an empty run with exit 5 from 3.12")
    def test_a_selection_where_nothing_ran_a_test_still_fails(self):
        wt = self.probe_repo({"tests/test_alpha.py": "# no tests\n", "tests/test_bravo.py": "# no tests\n"})
        p = self.red(wt, "run", HARNESS_TEST_JOBS="2")
        # the child's own words are kept out of the message: harness-red's check would read them as this run's
        self.assertEqual(p.returncode, 1, "an empty selection did not fail")
        self.assertRegex((p.stdout.splitlines() or [""])[0], r"\Aown tests: 2 files, exit [1-9]\d*\Z")


@unittest.skipUnless(GIT, "git is not installed")
class Slots(Probes, unittest.TestCase):

    def start(self, wt, log, **extra):
        """`harness-red run` in the background; killed at the end of the test if it is still running."""
        env = dict(self.env, PROBE_LOG=log, **extra)
        out = tempfile.TemporaryFile(mode="w+", encoding="utf-8", dir=self.tmp)
        self.addCleanup(out.close)
        proc = subprocess.Popen([sys.executable, TOOL, "run"], cwd=wt, env=env, stdin=subprocess.DEVNULL,
                                stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
        proc.said = out

        def stop():
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()

        self.addCleanup(stop)
        return proc

    def finish(self, proc, seconds=45):
        """The finished run as a CompletedProcess (stderr merged into stdout)."""
        try:
            proc.wait(timeout=seconds)
        except subprocess.TimeoutExpired:
            self.fail(f"harness-red run was still running after {seconds}s")
        proc.said.seek(0)
        return subprocess.CompletedProcess(proc.args, proc.returncode, proc.said.read(), "")

    def pair(self, *names):
        return self.probe_repo({f"tests/test_{n}.py": probe() for n in names})

    def test_without_a_job_setting_as_many_modules_run_at_once_as_there_are_cpus(self):
        if not 2 <= CPUS <= 12:
            self.skipTest(f"{CPUS} cpus: too few to show parallelism, or too many processes for a test")
        count = CPUS + 2
        wt = self.probe_repo({f"tests/test_m{i:02d}.py": probe() for i in range(count)})
        log = self.probe_log()
        # CPUS modules must be alive together to pass; two more than that are on offer
        p = self.red(wt, "run", PROBE_LOG=log, PROBE_PEERS=str(CPUS), PROBE_HOLD="1", HARNESS_TEST_TIMEOUT="20")
        summary = "\n".join(p.stdout.splitlines()[:2])
        self.assertEqual(p.returncode, 0, summary)
        self.assertSummary(p, f"own tests: {count} files, exit 0")
        self.assertEqual(len({e["pid"] for e in starts(log)}), count, summary)
        self.assertEqual(max_alive(events(log)), CPUS, events(log))

    def test_the_job_setting_is_read_as_the_timeout_is(self):
        names = ("alpha", "bravo", "charlie")
        other = os.path.join(self.tmp, "other-project")
        os.makedirs(other)
        for name, main, extra, peers, most in (
            ("environment", None, {"HARNESS_TEST_JOBS": "1"}, 0, 1),
            ("the worktree's settings", settings(1), {}, 0, 1),
            ("the environment over the settings", settings("1"), {"HARNESS_TEST_JOBS": "3"}, 3, 3),
            ("another project's session: the settings alone", settings("3"),
             {"HARNESS_TEST_JOBS": "1", "CLAUDE_PROJECT_DIR": other}, 3, 3),
            ("zero is no setting", None, {"HARNESS_TEST_JOBS": "0"}, min(2, CPUS), None),
            ("a word is no setting", None, {"HARNESS_TEST_JOBS": "many"}, min(2, CPUS), None),
        ):
            # no subTest: the first wrong row ends the test, so a broken setting costs one wait, not one per row
            wt = self.probe_repo({f"tests/test_{n}.py": probe() for n in names}, main)
            log = self.probe_log()
            p = self.red(wt, "run", PROBE_LOG=log, PROBE_PEERS=str(peers), PROBE_HOLD="1" if most == 1 else "0",
                         **dict({"HARNESS_TEST_TIMEOUT": "20"}, **extra))
            said = f"{name}: " + "\n".join(p.stdout.splitlines()[:2]) + p.stderr
            self.assertEqual(p.returncode, 0, said)
            self.assertEqual(len({e["pid"] for e in starts(log)}), 3, said)
            if most:
                self.assertEqual(max_alive(events(log)), most, f"{name}: {events(log)}")

    def test_two_runs_at_once_share_the_cap_and_waiting_for_a_slot_is_not_timed(self):
        # A fills both slots and holds them. B, another repository under the same HOME, must wait, for longer than its
        # own module timeout. C, under another HOME, has its own pool: once C's module runs, B has had its chance.
        first, second = self.pair("alpha", "bravo"), self.pair("charlie", "delta", "echo")
        third = self.pair("foxtrot")
        shared, apart, gate = self.probe_log(), self.probe_log(), os.path.join(self.tmp, "gate")
        a = self.start(first, shared, PROBE_RUN="a", PROBE_GATE=gate, HARNESS_TEST_JOBS="2", HARNESS_TEST_TIMEOUT="90")
        self.assertTrue(wait_until(lambda: len(starts(shared, "a")) == 2, 20),
                        f"the first run's two modules were never alive together: {starts(shared)}")
        b = self.start(second, shared, PROBE_RUN="b", HARNESS_TEST_JOBS="2", HARNESS_TEST_TIMEOUT="8")
        other_home = os.path.join(self.tmp, "home2")
        os.makedirs(other_home)
        c = self.start(third, apart, HOME=other_home, HARNESS_TEST_JOBS="2")
        self.assertTrue(wait_until(lambda: starts(apart), 30), "a run under another HOME did not get its own slots")
        self.assertFalse(wait_until(lambda: starts(shared, "b"), 9),
                         f"a second run started a module while the first held both slots: {starts(shared)}")
        self.assertIsNone(b.poll(), "the waiting run gave up")
        write(gate, "")
        for proc, count in ((a, 2), (b, 3), (c, 1)):
            p = self.finish(proc)
            self.assertEqual(p.returncode, 0, p.stdout)
            self.assertSummary(p, f"own tests: {count} files, exit 0")
        self.assertEqual(len({e["pid"] for e in starts(shared, "b")}), 3, events(shared))
        self.assertLessEqual(max_alive(events(shared)), 2, events(shared))

    def test_a_terminated_or_killed_run_frees_its_slots(self):
        for how in (signal.SIGTERM, signal.SIGKILL):
            first, second = self.pair("alpha", "bravo"), self.pair("charlie", "delta")
            held, after = self.probe_log(), self.probe_log()
            never = os.path.join(self.tmp, "never")
            a = self.start(first, held, PROBE_GATE=never, HARNESS_TEST_JOBS="2", HARNESS_TEST_TIMEOUT="90")
            self.assertTrue(wait_until(lambda: len(starts(held)) == 2, 20),
                            f"the run's two modules were never alive together: {starts(held)}")
            pids = [e["pid"] for e in starts(held)]
            a.send_signal(how)
            if how == signal.SIGKILL:                   # nothing can unwind: the whole tree is killed from outside
                for pid in pids:
                    kill_pid(pid)
            self.finish(a, 20)
            self.assertTrue(wait_until(lambda: not any(map(is_alive, pids)), 10),
                            f"{how.name}: modules of the stopped run are still alive")
            # both slots are free again: two modules that need each other run
            p = self.finish(self.start(second, after, PROBE_PEERS="2", HARNESS_TEST_JOBS="2",
                                       HARNESS_TEST_TIMEOUT="25"))
            self.assertEqual(p.returncode, 0, f"after {how.name}: " + "\n".join(p.stdout.splitlines()[:2]))
            self.assertEqual(len(starts(after)), 2, how.name)

    def test_each_module_is_timed_from_its_own_start_and_one_over_the_limit_is_stopped(self):
        # One slot: the others wait about the whole limit behind the hanging module, then still get their own.
        alpha, bravo, charlie = "tests/test_alpha.py", "tests/test_bravo.py", "tests/test_charlie.py"
        hanging = probe().replace('log("start")\n', 'log("start")\n        for _ in range(120): time.sleep(0.5)\n')
        modules = {alpha: hanging, bravo: probe(), charlie: probe(last=failing(2 + 3, 6))}
        wt = self.probe_repo(modules)
        log = self.probe_log()
        began = time.monotonic()
        p = self.red(wt, "run", PROBE_LOG=log, HARNESS_TEST_JOBS="1", HARNESS_TEST_TIMEOUT="10")
        took = time.monotonic() - began
        summary = "\n".join(p.stdout.splitlines()[:2])
        self.assertEqual(p.returncode, 1, summary)
        self.assertNotIn("Traceback", p.stderr)
        self.assertSummary(p, r"own tests: 3 files, .+ timed out after 10s and was stopped")
        self.assertModule(p, alpha, "not ok", others=modules)
        self.assertModule(p, bravo, "ok", others=modules)
        self.assertModule(p, charlie, "failed", others=modules)
        ran = {e["module"]: e["pid"] for e in starts(log)}
        self.assertEqual(sorted(ran), ["test_alpha", "test_bravo", "test_charlie"], summary)
        self.assertTrue(wait_until(lambda: not is_alive(ran["test_alpha"]), 10), "the hanging module was not stopped")
        self.assertLess(took, 55, "the hanging module ran to its own end")


if __name__ == "__main__":
    unittest.main()
