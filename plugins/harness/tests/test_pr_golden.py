"""Tests for the golden documents in harness-pr (#959): a ticket pull request that changes source changes a golden
document too, or a commit of it says why not; `open` and `ready` refuse one that does neither.

    python3 -m unittest discover -s plugins/harness/tests -p test_pr_golden.py

The fixtures are pr_support's. On the template's main are the golden page, two more documents of the set (named by the
committed HARNESS_GOLDEN_DOCS) and widget.py; the branch changes widget.py and adds its test.
"""

from __future__ import annotations

import unittest

from pr_support import *  # noqa: F401,F403

ENTRY = "docs/golden.md"
LINE = "Docs: none, because"
REASON = "the output is the same"
# A commit of main has the line as well: only the branch's own commits may answer for the branch.
MAIN_MESSAGE = f"Add the golden page\n\n{LINE} main has just begun"
SETTINGS = {"env": {"HARNESS_GOLDEN_DOCS": "docs/design.md,docs/contracts/**",
                    "HARNESS_SOURCE_EXEMPT": "docs/**,**/*.md,.claude/**,assets/**"}}
IN_PROCESS_OFF = {"HARNESS_TEST_SUBPROCESS": "1"}


def part(body, heading):
    """The text below `## <heading>` in a pull request's text, None without that heading."""
    found = [text for text in ("\n" + body).split("\n## ")[1:] if text.split("\n", 1)[0].strip() == heading]
    if len(found) > 1:
        raise AssertionError(f"{len(found)} parts `## {heading}` in:\n{body}")
    return found[0].partition("\n")[2].strip() if found else None


class OpenCase(CopiedWorktree, WorktreeTest):
    def fresh(self):
        """The repositories as the template has them."""
        for path in (self.origin, self.main):
            shutil.rmtree(path)
        self.make_repos()

    def commit(self, message, *paths, repo=None):
        """Commit one more line in each of `paths` (none: an empty commit) on the branch, or in `repo`."""
        repo = repo or self.wt
        for path in paths:
            full = os.path.join(repo, path)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "a", encoding="utf-8") as fh:
                fh.write("# one more line\n")
        self.git(repo, "add", "-A")
        self.git(repo, "commit", "-q", "--allow-empty", "-m", message)

    def remote_head(self):
        return self.git(self.origin, "for-each-ref", "--format=%(objectname)", f"refs/heads/{BRANCH}")

    def open(self, prior=None, **env):
        """`harness-pr open 12`; `prior` is the text of the pull request that is already open."""
        self.outputs(**{"harness-board": {"show": {"stdout": json.dumps(board_ticket("low"))}},
                        "harness-red": {"status": {"stdout": json.dumps(RED_RECORD)}}})
        pulls = [] if prior is None else [{"number": 34, "url": PR_URL, "body": prior}]
        self.scenario([{"match": ["pr", "list"], "stdout_json": pulls},
                       {"match": ["pr", "create"], "stdout": PR_URL + "\n"},
                       {"match": ["pr", "edit", "34"], "stdout": PR_URL + "\n"}])
        return self.pr("open", "12", cwd=self.wt, **env)

    def writes(self):
        return [c for c in self.gh_calls() if c["argv"][:2] in (["pr", "create"], ["pr", "edit"])]

    def assertOpened(self, p, how="create"):
        """The pull request's text, after an `open` that pushed the branch and made or updated the request."""
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.remote_head(), self.git(self.wt, "rev-parse", "HEAD"))
        self.assertEqual([c["argv"][1] for c in self.writes()], [how])
        return self.writes()[0]["stdin"]

    def assertOpenRefused(self, p, remote=""):
        """Exit 1 that says what to do, nothing pushed (the remote branch is still at `remote`, "" for none), and no
        pull request made or changed."""
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertNotIn("Traceback", p.stderr)
        self.assertIn(ENTRY, p.stderr)
        self.assertIn(LINE, p.stderr)
        self.assertEqual(self.remote_head(), remote)
        self.assertEqual(self.writes(), [])
        self.assertNotIn("comment", [argv[0] for argv in self.stub_calls("harness-board")])


class GoldenCase(OpenCase):
    """main has the page, the rest of the set and widget.py; the branch is one commit ahead of it."""

    @classmethod
    def extend_template(cls, git, origin, main, wt):
        for path in (ENTRY, "docs/design.md", "docs/contracts/tools.md", "docs/notes.md"):
            write(os.path.join(main, path), "# Page\n")
        write(os.path.join(main, ".claude", "settings.json"), json.dumps(SETTINGS))
        write(os.path.join(main, "widget.py"), "def frob():\n    return 1\n")
        git(main, "add", "-A")
        git(main, "commit", "-q", "-m", MAIN_MESSAGE)
        git(main, "push", "-q", "origin", "main")
        git(wt, "reset", "-q", "--hard", "origin/main")
        write(os.path.join(wt, "widget.py"), "def frob():\n    return 2\n")
        write(os.path.join(wt, "tests", "test_widget.py"), "def test_frob():\n    assert True\n")
        git(wt, "add", "-A")
        git(wt, "commit", "-q", "-m", "Add the widget")


class OpenWithGolden(GoldenCase):
    def test_open_refuses_source_without_documents(self):
        p = self.open(**IN_PROCESS_OFF)
        self.assertOpenRefused(p)
        self.assertRegex(p.stderr, r"(?<![\w/])widget\.py")
        self.assertIn("docs/contracts/", p.stderr)          # the whole set, not the page alone
        self.assertNotIn("tests/test_widget.py", p.stderr)
        # A page outside the set does not count, and of seven source files five are named.
        source = [f"lib/part{n}.py" for n in range(1, 7)]
        self.commit("Add the parts", "docs/notes.md", *source)
        p = self.open()
        self.assertOpenRefused(p)
        named = re.findall(r"(?<![\w/])(?:widget|lib/part\d)\.py", p.stderr)
        self.assertEqual(len(set(named)), 5, p.stderr)

    def test_open_takes_a_changed_document_or_a_reason(self):
        other = "the flag is for tests only"
        cases = [  # (the commits after the first: message, paths), what the part holds, what it does not
            ("the page", [("Say it on the page", [ENTRY])], [ENTRY], []),
            ("another document of the set", [("Say it in the design", ["docs/design.md", "docs/notes.md"])],
             ["docs/design.md"], ["docs/notes.md", ENTRY]),
            ("a reason", [(f"Tidy the widget\n\n{LINE} {REASON}", ["widget.py"])], [REASON], []),
            ("two reasons", [(f"Tidy\n\n{LINE} {REASON}", ["widget.py"]), (f"Add a flag\n\n{LINE} {other}", [])],
             [REASON, other], []),
        ]
        for name, commits, held, absent in cases:
            with self.subTest(name):
                self.fresh()
                for message, paths in commits:
                    self.commit(message, *paths)
                documents = part(self.assertOpened(self.open()), "Documents")
                self.assertIsNotNone(documents, "no part ## Documents")
                for text in held:
                    self.assertIn(text, documents)
                for text in [*absent, "main has just begun"]:
                    self.assertNotIn(text, documents)

    def test_an_update_writes_the_documents_again(self):
        self.commit("Say it on the page", ENTRY)
        prior = (f"Closes #12\n\n## Summary\nOld.\n\n## Notes\nKeep this note.\n\n## Documents\n{LINE} it was early\n\n"
                 "## Review\nKeep this review.\n\n## Risks\nNone noted.\n")
        body = self.assertOpened(self.open(prior), "edit")
        documents = part(body, "Documents")
        self.assertIsNotNone(documents, "no part ## Documents")
        self.assertIn(ENTRY, documents)
        self.assertNotIn("it was early", body)
        self.assertEqual(part(body, "Notes"), "Keep this note.")
        self.assertEqual(part(body, "Review"), "Keep this review.")

    def test_only_source_counts(self):
        self.git(self.wt, "reset", "-q", "--hard", "origin/main")
        # assets/** is exempt by the project's own setting.
        self.commit("Test the widget", "tests/test_widget.py", "README.md", "assets/logo.svg")
        self.assertOpened(self.open())
        pushed = self.remote_head()
        self.commit("Change the widget", "widget.py")
        p = self.open(prior="Closes #12\n")
        self.assertOpenRefused(p, remote=pushed)
        self.assertRegex(p.stderr, r"(?<![\w/])widget\.py")
        for exempt in ("tests/test_widget.py", "README.md", "assets/logo.svg"):
            self.assertNotIn(exempt, p.stderr)

    def test_a_reason_must_say_something(self):
        for line in (LINE, f"{LINE} ...", f"{LINE}\n{REASON}"):
            with self.subTest(line):
                self.fresh()
                self.git(self.wt, "commit", "-q", "--amend", "-m", f"Add the widget\n\n{line}")
                self.assertOpenRefused(self.open())


class OpenWithoutThePage(OpenCase):
    """pr_support's own template: main has no page."""

    def test_the_rule_starts_with_the_page(self):
        def page_on_main():
            self.commit("Add the golden page", ENTRY, repo=self.main)

        def pushed():
            page_on_main()
            self.git(self.main, "push", "-q", "origin", "main")

        def no_remote_main():
            page_on_main()
            self.git(self.main, "update-ref", "-d", "refs/remotes/origin/main")

        cases = [  # (name, what happens before the open, does the rule apply)
            ("no page", lambda: None, False),
            ("the branch adds another document", lambda: self.commit("Add notes", "docs/notes.md"), False),
            ("only the branch has the page", lambda: self.commit("Add the page", ENTRY), False),
            ("origin/main has none, the local main has", page_on_main, False),
            # The branch was cut before the page came: main's change to the page is not the branch's.
            ("origin/main has the page", pushed, True),
            ("no origin/main, and main has the page", no_remote_main, True),
        ]
        for name, prepare, applies in cases:
            with self.subTest(name):
                self.fresh()
                prepare()
                p = self.open()
                if applies:
                    self.assertOpenRefused(p)
                else:
                    self.assertIsNone(part(self.assertOpened(p), "Documents"))


class ReadyWithGolden(GoldenCase):
    """`ready` reads the pull request from GitHub: there is no worktree and no branch here."""

    def setUp(self):
        super().setUp()
        self.git(self.main, "worktree", "remove", "--force", self.wt)
        self.git(self.main, "branch", "-q", "-D", BRANCH)

    def ready(self, files, messages, failing=None, **env):
        """`harness-pr ready 34` of a pull request with `files` and a commit per message, as the REST lists
        pulls/34/files and pulls/34/commits give them, with or without ?per_page=100; `failing` names the list that
        cannot be read."""
        commits = [pr_commit(char, at(9)) for char, _ in zip("abcdef", messages)]
        for commit, message in zip(commits, messages):
            commit["commit"]["message"] = message
        pages = [{"contains": ["api", f"{PULL}/{what}{query}"]} for what in ("files", "commits")
                 for query in ("", "?per_page=100") if what == failing]
        paged = f"{PULL}/commits?per_page=100"
        slurped = [{"contains": ["api", route, "--slurp"], "stdout_json": [commits]}
                   for route in (f"{PULL}/commits", paged)]
        view = {"url": PR_URL, "title": "Add the widget (#12)", "closingIssuesReferences": [{"number": 12}],
                "labels": []}
        self.scenario([gate_failure(entry) for entry in pages] + slurped
                      + [{"contains": ["api", paged], "stdout_json": commits}] + gate_calls(commits=commits)
                      + files_calls(34, files)
                      + [REPO_VIEW, {"match": ["pr", "ready", "34"], "stdout": ""},
                         {"match": ["pr", "view", "34", "--json"], "stdout_json": view},
                         {"match": ["issue", "view"], "stdout_json": {"state": "OPEN", "labels": []}}])
        if os.path.exists(self.notify_log):
            os.unlink(self.notify_log)
        return self.pr("ready", "34", **env)

    def marked(self):
        return [argv for argv in self.gh_argv() if argv[:2] == ["pr", "ready"]]

    def assertReadyRefused(self, p):
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertNotIn("Traceback", p.stderr)
        self.assertEqual(self.marked(), [])
        self.assertEqual(self.stub_calls("harness-board"), [])
        self.assertEqual(self.notifications(), [])

    def test_ready_refuses_too(self):
        refused = [("no document, no line", ["widget.py", "docs/notes.md"], ["Add the widget", "Fix it"]),
                   ("a line without a reason", ["widget.py"], ["Add the widget", f"Fix it\n\n{LINE}"])]
        for n, (name, files, messages) in enumerate(refused):
            with self.subTest(name):
                p = self.ready(files, messages, **({} if n else IN_PROCESS_OFF))
                self.assertReadyRefused(p)
                for text in (ENTRY, LINE, "widget.py"):
                    self.assertIn(text, p.stderr)
        many = [f"lib/part{n}.py" for n in range(FILES_PAGE)]
        taken = [("the line in one of the commits", ["widget.py"], ["Add it", f"Fix it\n\n{LINE} {REASON}", "More"]),
                 ("a document on GitHub's second page", [*many, "docs/design.md"], ["Add the widget"]),
                 ("no source", ["tests/test_widget.py", "README.md", "assets/logo.svg"], ["Test the widget"])]
        for name, files, messages in taken:
            with self.subTest(name):
                p = self.ready(files, messages)
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                self.assertEqual(self.marked(), [["pr", "ready", "34"]])
                self.assertEqual([argv[:3] for argv in self.stub_calls("harness-board")],
                                 [["status", "12", "in-review"]])
                self.assertEqual(len(self.notifications()), 1)

    def test_ready_refuses_when_github_cannot_be_read(self):
        for failing in ("files", "commits"):
            with self.subTest(failing):
                p = self.ready(["widget.py"], ["Add the widget"], failing=failing)
                self.assertReadyRefused(p)
                self.assertIn(GATE_FAILURE_TEXT, p.stderr)


if __name__ == "__main__":
    unittest.main()
