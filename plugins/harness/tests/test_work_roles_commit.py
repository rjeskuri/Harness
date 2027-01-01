"""`harness-work role wait` commits a Codex writer's changes from outside its sandbox (#594).

The fake Codex writes EDITS (path -> text) in the role's cwd and FINAL as its final message. A test-author's commit
holds test files only, a coder's no test file that differs from the red record; a cross-role edit commits nothing,
gives outcome `error` naming the paths and leaves the worktree as the role left it. The breaker never commits.
Of a coder's report, Codex's or Gemini's, the commit message keeps the `Docs: none, because <reason>` lines (#956).
"""
import json
from pathlib import Path
import subprocess
import sys

from test_work_gemini_writers import GeminiWriterFixture
from work_roles_support import PLUGIN, WriterFixture
from work_support import setUpModule, tearDownModule, write

FAILING = ("import unittest\n\n\nclass WidgetTest(unittest.TestCase):\n"
           "    def test_size(self):\n        self.assertEqual(len('widget'), 3)\n")
SOURCE = "def size():\n    return 3\n"
LOG_ONLY = "Docs: none, because only a log text changed"
NO_PAGE = "Docs: none, because no page names the helper"
# The start of a coder's final message; its report also writes about the line, without beginning one.
REPORT = "Reword the size log\n\nThe tests pass.\nI chose Docs: none, because the page is still true.\n"


class WriterCommits(WriterFixture):
    def finish(self, role, edits, final="Do the work\n", *extra):
        """Start `role` with the fake writing `edits` and `final`, then `role wait --json`: (process, record)."""
        self.environment.update(EDITS=json.dumps(edits), FINAL=final)
        start = self.start(role, *extra)
        self.assertEqual(start.returncode, 0, start.stdout + start.stderr)
        end = self.invoke("wait", json.loads(start.stdout)["id"], "--timeout", "10", "--json")
        self.assertNotIn("Traceback", end.stderr)
        try:
            record = json.loads(end.stdout)
        except ValueError:
            self.fail(f"role wait printed no record: {end.stdout!r} {end.stderr!r}")
        return end, record

    def head(self, tree=None):
        return self.git(tree or self.linked, "rev-parse", "HEAD")

    def changed(self, tree=None):
        """The paths that differ from HEAD in `tree`, staged or not, and its untracked files."""
        tree = tree or self.linked
        return set(self.git(tree, "diff", "--name-only", "HEAD").split()
                   + self.git(tree, "ls-files", "--others", "--exclude-standard").split())

    def committed(self):
        return set(self.git(self.linked, "show", "--name-only", "--format=", "HEAD").split())

    def assert_one_commit(self, before, edits, final, role, record):
        self.assertEqual(self.git(self.linked, "log", "-1", "--format=%P"), before, "not one new commit")
        self.assertEqual(self.git(self.linked, "symbolic-ref", "--short", "HEAD"), "t/12-role")
        self.assertEqual(self.committed(), set(edits))
        self.assertEqual(self.git(self.linked, "log", "-1", "--format=%s"), final.splitlines()[0])
        self.assertIn(f"Role: {role} (Codex {record['model']})", self.git(self.linked, "log", "-1", "--format=%B"))
        self.assertEqual(self.changed(), set())

    def red_tests(self):
        """tests/test_widget.py committed on the ticket branch and proven red by harness-red check."""
        write(str(Path(self.linked) / "tests/test_widget.py"), FAILING)
        self.git(self.linked, "add", "-A")
        self.git(self.linked, "commit", "-qm", "Add widget tests")
        red = subprocess.run([sys.executable, str(PLUGIN / "bin/harness-red"), "check", "--worktree", self.linked,
                              "--json"], cwd=self.linked, env=self.environment, capture_output=True, text=True,
                             timeout=120)
        self.assertEqual(red.returncode, 0, red.stdout + red.stderr)
        self.assertEqual(json.loads(red.stdout)["test_files"], ["tests/test_widget.py"])

    def finish_ok(self, role, edits, final, *extra):
        """An ok run: one commit of exactly `edits`, or with no edits no commit at all."""
        before = self.head()
        end, record = self.finish(role, edits, final, *extra)
        self.assertEqual(end.returncode, 0, end.stdout + end.stderr)
        self.assertEqual(record["outcome"], "ok")
        if edits:
            self.assert_one_commit(before, edits, final, role, record)
        else:
            self.assertEqual(self.head(), before)

    def test_test_author_commits_its_test_files(self):
        for edits, final, extra in (
            ({}, "Nothing to add\n", ()),
            ({"tests/test_widget.py": FAILING, "lib/test_parse.py": "x = 1\n"},
             "Add widget tests\n\nThe parser too.\n", ()),
            ({"widget_test.py": "y = 2\n", "tests/fixtures/data.txt": "z\n"},
             "Pin parser edge cases\n", ("--model", "gpt-6.2-sol-mini")),
        ):
            with self.subTest(files=sorted(edits)):
                self.finish_ok("test-author", edits, final, *extra)

    def test_coder_commits_source_once_the_tests_are_red(self):
        self.red_tests()
        for edits, final in (({}, "Nothing to change\n"),
                             ({"widget.py": SOURCE, "lib/helpers.py": "VALUE = 3\n"},
                              "Implement widget size\n\nReturns three.\n")):
            with self.subTest(files=sorted(edits)):
                self.finish_ok("coder", edits, final)

    def message_lines(self):
        """The commit message of HEAD, line by line, without its empty lines."""
        return [line for line in self.git(self.linked, "log", "-1", "--format=%B").splitlines() if line.strip()]

    def test_the_docs_line_reaches_the_commit(self):
        self.red_tests()
        for path, docs in (("widget.py", [LOG_ONLY]), ("helpers.py", [LOG_ONLY, NO_PAGE])):
            with self.subTest(docs=docs):
                final = REPORT + "\n" + "\nThe helper moved too.\n".join(docs) + "\n\nNothing is left to do.\n"
                self.finish_ok("coder", {path: SOURCE}, final, "--model", "gpt-6.2-sol-mini")
                self.assertEqual(self.message_lines(),
                                 ["Reword the size log", *docs, "Role: coder (Codex gpt-6.2-sol-mini)"])

    def test_a_docs_line_without_a_reason_is_left_out(self):
        self.red_tests()
        bare = "Docs: none, because"
        for role, path, docs, kept in (
            ("coder", "widget.py", [bare], []),
            ("coder", "helpers.py", [bare + "  ", LOG_ONLY, bare], [LOG_ONLY]),
            ("test-author", "tests/test_more.py", [LOG_ONLY], []),
        ):
            with self.subTest(role=role, docs=docs):
                final = REPORT + "\n" + "\n".join(docs) + "\nNothing is left to do.\n"
                self.finish_ok(role, {path: "VALUE = 3\n"}, final, "--model", "gpt-6.2-sol-mini")
                self.assertEqual(self.message_lines(),
                                 ["Reword the size log", *kept, f"Role: {role} (Codex gpt-6.2-sol-mini)"])

    def test_project_test_patterns_decide_what_a_test_is(self):
        write(str(Path(self.repo) / ".claude/settings.json"), json.dumps({"env": {"HARNESS_TEST_PATTERNS": "checks/**"}}))
        self.git(self.repo, "add", "-f", ".claude/settings.json")
        self.git(self.repo, "commit", "-qm", "Project test patterns")
        self.finish_ok("test-author", {"checks/widget_check.py": "assert True\n"}, "Add widget checks\n")

    def test_cross_role_edits_commit_nothing(self):
        self.red_tests()
        for role, edits, offending in (
            ("test-author", {"tests/test_more.py": "x = 1\n", "widget.py": SOURCE}, ["widget.py"]),
            ("test-author", {"lib/parse.py": "y = 1\n", "lib/emit.py": "z = 1\n"}, ["lib/parse.py", "lib/emit.py"]),
            ("coder", {"widget.py": SOURCE, "tests/test_widget.py": FAILING.replace("3)", "6)")},
             ["tests/test_widget.py"]),
            ("coder", {"widget.py": SOURCE, "tests/test_extra.py": "x = 1\n"}, ["tests/test_extra.py"]),
        ):
            with self.subTest(role=role, files=sorted(edits)):
                self.git(self.linked, "reset", "-q", "--hard")
                self.git(self.linked, "clean", "-qfd")
                before = self.head()
                end, record = self.finish(role, edits)
                self.assertNotEqual(end.returncode, 0, end.stdout)
                self.assertEqual(record["outcome"], "error")
                for path in offending:
                    self.assertIn(path, record["error"])
                self.assertEqual(self.head(), before)
                self.assertEqual(self.git(self.linked, "diff", "--cached", "--name-only"), "")
                self.assertEqual(self.changed(), set(edits))
                for rel, text in edits.items():
                    self.assertEqual(Path(self.linked, rel).read_text(), text)

    def test_sandboxed_breaker_never_commits(self):
        # Its scratch keeps the cheat for harness-red scratch run; the orchestrator removes it as today.
        scratch = self.make_scratch()
        before = (self.head(), self.head(str(scratch)))
        edits = {"widget.py": SOURCE, "lib/helpers.py": "VALUE = 3\n"}
        end, record = self.finish("test-breaker", edits, "Cheat\n", "--scratch", str(scratch))
        self.assertEqual(end.returncode, 0, end.stdout + end.stderr)
        self.assertEqual((record["outcome"], record["sandbox"]), ("ok", "workspace-write"))
        self.assertEqual((self.head(), self.head(str(scratch))), before)
        self.assertEqual(self.changed(), set())
        self.assertEqual(self.changed(str(scratch)), set(edits))


class GeminiWriterCommits(GeminiWriterFixture):
    def test_the_docs_line_reaches_the_commit(self):
        write(str(Path(self.linked) / "tests/test_widget.py"), FAILING)
        self.git(self.linked, "add", "-A")
        self.git(self.linked, "commit", "-qm", "Add widget tests")
        self.prove_red()
        before = self.head()
        self.agy_state(edits={"widget.py": SOURCE}, reply=f"{REPORT}\n{LOG_ONLY}\n\nNothing is left to do.\n")
        record = self.wait(self.started(self.start("coder")))
        self.assert_settled(record, "coder", before, {"widget.py"}, "Reword the size log")
        message = self.git(self.linked, "log", "-1", "--format=%B")
        self.assertEqual([line for line in message.splitlines() if line.strip()],
                         ["Reword the size log", LOG_ONLY, f"Role: coder (Gemini {record['model']})"])
