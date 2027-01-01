"""Tests for what the daily review of the golden documents is sent (ticket #960): `harness-golden review --print`.

    python3 -m unittest discover -s plugins/harness/tests -p test_golden_review.py

The fixtures are in golden_support.py, with a scripted `gh` and a scripted `claude`. What an answer may hold and what it
changes is pinned in test_golden_findings.py. The tests look for a word that each part of the project holds, and for the
number in front of it on its line, never for the words or headings of the prompt itself.

Settled here, where the ticket does not say: a review at a commit is a good `review --answer FILE --sha SHA`, also one
that finds nothing; a document is not sent a second time as a changed file, at least not one that is sent by section; a
quote of an open finding is text of its file, so it goes when the file is protected; a setting's value that looks like a
secret stays here whatever its name is, and so does the part of a secret that the cut of a ticket's body leaves over; a
line that looks like a heading inside a fenced block starts no section; the limit counts the bytes that are printed,
with their line numbers; a prompt that leaves files out for their size uses at least two thirds of it; that the tickets
could not be read is told where they would stand; settings that are committed broken stop the tool also when they are
repaired in the working tree, and the line on stderr names the settings.

Left open (not pinned): every word of the prompt, so also that it calls what follows data, asks for at most five
findings and asks whether each known one still holds; how the number of a line is set off from its text; which 20 paths
are named, and whether protected source files are counted or named; what gives way first when the tickets or documents
alone are over the limit, beyond that the entry page stays; how the sections of a large document that are not sent are
told, what stands before its first `## ` heading, and which sections go without an earlier review; whether a section
counts that names a deleted file, or the file of an open finding; a reviewed commit that is no ancestor of the main
branch or is gone; a settings file that is broken only in the working tree; a closed finding; a project without an entry
page or without `CLAUDE.md`; `--print` together with `--answer`, `--sha` or `--json`.
"""

from __future__ import annotations

import json
import os
import re
import sys
import unittest

sys.dont_write_bytecode = True

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import gitrepo_support  # noqa: E402
import golden_support  # noqa: E402
from claude_support import install, invocations, provide  # noqa: E402
from golden_support import ENTRY, GoldenTest, commit, git, tearDownModule, write  # noqa: E402,F401

APP, RULES, DESIGN, SETTINGS = "src/app.py", "CLAUDE.md", "docs/design.md", ".claude/settings.json"
ON_PAGE = (f"{ENTRY}:3", "The parts are in")      # a place in the entry page of the template
GITHUB = "gh" + "p_" + "aB3" * 12
LIMIT = 600_000  # bytes of the whole prompt
WHOLE = 60_000  # bytes up to which a document is sent whole
MOST_PATHS = 20
# What an answer has to hold for `review --answer` (docs/contracts/bin-tools.md), so the prompt has to ask for it.
ANSWER = ("findings", "kind", "title", "change", "private", "proof", "quote", "known", "number", "holds", "why",
          "contradiction", "disagree", "rule", "decision")

_FAKE = {}


def setUpModule():
    golden_support.setUpModule()
    _FAKE["root"] = golden_support._ROOT["path"]
    _FAKE["claude"] = install(_FAKE["root"])
    _FAKE["gh"] = os.path.join(_FAKE["root"], "gh")
    with open(_FAKE["gh"], "w", encoding="utf-8") as fh:
        fh.write(f'#!/bin/sh\nexec "{sys.executable}" "{os.path.join(HERE, "fakegh.py")}" "$@"\n')
    os.chmod(_FAKE["gh"], 0o755)
    gitrepo_support.register_inproc_fakegh(_FAKE["gh"])


def settings(**env):
    return json.dumps({"env": env})


def ticket(number, title, body="Nothing more.", state="OPEN", **more):
    return {"number": number, "title": title, "state": state, "body": body, **more}


def finding(title, *proof, kind="contradiction"):
    return {"kind": kind, "title": title, "change": "Say it in one place.", "private": False,
            "proof": [{"at": at, "quote": quote} for at, quote in proof]}


def found(words, prompt):
    """Those of the words that the prompt has. Compare this, not the prompt: a failure would print all of it."""
    return [word for word in words if word in prompt]


def numbers(word, prompt):
    """The line numbers that the prompt gives the lines with this word: the last number before it on its line."""
    return {int(number) for line in prompt.split("\n") if word in line
            for number in re.findall(r"\d+", line.split(word)[0])[-1:]}


def line_of(word, text):
    """The number of the one line of `text` that has the word."""
    line, = [number for number, line in enumerate(text.split("\n"), 1) if word in line]
    return line


def sized(head, size, tail=""):
    """A text of `size` bytes from `head` to `tail`, in about a third as many characters."""
    room = size - len(f"{head}{tail}".encode())
    return head + "€" * (room // 3) + "x" * (room % 3) + tail


class Review(GoldenTest):
    """A project on GitHub, with no open ticket until `board` says so."""

    def setUp(self):
        super().setUp()
        git(self.repo, "remote", "add", "origin", "https://github.com/o/r.git")
        self.board()

    def run_tool(self, *args, cwd=None, **extra):
        # Always the scripted programs: without these the tool would look for the real ones on PATH.
        fakes = {"HARNESS_CLAUDE": _FAKE["claude"], "HARNESS_GH": _FAKE["gh"],
                 "FAKEGH_SCENARIO": os.path.join(self.tmp, "gh.json")}
        return super().run_tool(*args, cwd=cwd, **{**fakes, **extra})

    def board(self, *tickets, readable=True):
        """What GitHub has, whichever way the tool lists it; not `readable`, every call of gh fails."""
        still_open = [{key: row[key] for key in ("number", "title", "body")} for row in tickets
                      if row["state"] == "OPEN" and not row.get("pull_request")]
        calls = [{"match": ["issue", "list"], "stdout_json": still_open}, {"issue_list": tickets}]
        write(self.tmp, "gh.json", json.dumps({"calls": calls if readable else []}))

    def stored(self):
        """The bytes of the findings file, None without one."""
        path = os.path.join(self.repo, ".git", "harness-golden", "findings.json")
        if not os.path.exists(path):
            return None
        with open(path, "rb") as fh:
            return fh.read()

    def review(self, *findings, known=(), sha=None):
        """A review at the commit `sha`, or at the main branch, whose answer has these findings, all of them good."""
        write(self.tmp, "answer.json", json.dumps({"findings": findings, "known": known}))
        done = json.loads(self.ok("review", "--answer", os.path.join(self.tmp, "answer.json"), "--json",
                                  *(("--sha", sha) if sha else ())))
        self.assertEqual(len(done["new"]), len(findings), done)

    def printed(self, *args, **kw):
        """The prompt. Printing it starts no model and keeps nothing, so it is no review either."""
        before = self.stored()
        provide(_FAKE["root"], [""], reply="{}")
        prompt = self.ok("review", "--print", *args, **kw)
        self.assertEqual(invocations(_FAKE["root"]), [])
        self.assertEqual(self.stored(), before)
        return prompt

    def assertOnly(self, expected, words, prompt):
        """Of these words, the prompt has the expected ones."""
        self.assertEqual(found(words, prompt), [word for word in words if word in expected])

    # ------------------------------------------------------------ the parts
    def test_print_has_documents_code_and_tickets(self):
        hidden = {"DEPLOY_TOKEN": "token_value", "API_KEY_FILE": "key_value", "SECRET_SALT": "salt_value",
                  "DB_PASSWORD": "password_value"}
        commit(self.repo, "Describe the project", {
            ENTRY: "# Golden\n\nThe entry_text.\nIt runs at six.\n", RULES: "# Rules\nThe rules_text.\n",
            DESIGN: "# Design\n\n\n\nThe design_text.\n", APP: "START = 'seven'\n\n\n\n\napp_text = True\n",
            SETTINGS: settings(HARNESS_GOLDEN_DOCS=DESIGN, CLAUDE_VERIFY_CMD="make setting_text", **hidden)})
        # The body is cut at 2,000 characters, which are more bytes here.
        self.board(ticket(901, "ticket_title", "é" * 1900 + " body_text " + "x" * 109 + "body_end"),
                   ticket(902, "A closed one", "closed_body", "CLOSED"),
                   ticket(903, "A pull request", "pull_body", pull_request=True))
        proof = (f"{ENTRY}:4", "It runs at six."), (f"{APP}:1", "START = 'seven'")
        self.review(finding("dropped_title", *proof), finding("closed_title", *proof, kind="rule"),
                    finding("open_title", *proof, kind="decision"))
        self.ok("drop", "1", "--why", "on purpose")
        self.review(known=[{"number": 2, "holds": False, "why": "It is right now."}])

        self.started = False      # a real process
        prompt = self.printed()
        parts = ["entry_text", "rules_text", "design_text", "setting_text", "ticket_title", "body_text", "open_title",
                 "app_text"]
        self.assertEqual(found([*parts, "dropped_title"], prompt), [*parts, "dropped_title"])
        self.assertEqual(sorted(parts, key=prompt.index), parts)
        self.assertLess(prompt.index("body_text"), prompt.index("dropped_title"))
        self.assertLess(prompt.index("dropped_title"), prompt.index("app_text"))
        lines = {"entry_text": {3}, "rules_text": {2}, "design_text": {5}, "app_text": {6}}
        self.assertEqual({word: numbers(word, prompt) for word in lines}, lines)
        self.assertEqual(found(["body_end", "closed_body", "pull_body", *hidden.values()], prompt), [])

        task = prompt[:prompt.index("entry_text")]
        self.assertEqual([word for word in ANSWER if not re.search(rf"\b{word}\b", task)], [])
        self.assertIn("901", prompt)
        # An answer names a known finding by its number, and the open one is number 3.
        at = prompt.index("open_title")
        self.assertRegex(prompt[max(0, at - 300):at + 300], r"\b3\b")

        # It is the main branch's commit, whatever is checked out or edited: origin/main as last fetched, else main.
        main, side = [*parts, "dropped_title"], ["side_page", "side_code"]
        git(self.repo, "switch", "-q", "-c", "side")
        sha = commit(self.repo, "Say it on a branch", {ENTRY: "# Golden\n\nThe side_page.\n", APP: "side_code = 1\n"})
        write(self.repo, APP, "draft_code = 1\n")
        words = [*main, *side, "draft_code"]
        self.assertOnly(main, words, self.printed("--repo", self.repo, cwd=self.tmp))
        git(self.repo, "update-ref", "refs/remotes/origin/main", sha)
        self.assertOnly([word for word in words if word not in ("entry_text", "app_text", "draft_code")], words,
                        self.printed())

    # ------------------------------------------------------------ what must stay here
    def test_protected_files_are_never_sent(self):
        """An open finding names src/people.py, which must not let it out either."""
        commit(self.repo, "Add the people", {
            "src/people.py": "people_text = 1\nquoted_text = 2\n", SETTINGS: settings(GREETING=GITHUB)})
        self.review(finding("It names people", ON_PAGE, ("src/people.py:2", "quoted_text = 2")))
        words = {APP: "app_text", ".env": "env_text", "data/rows.py": "data_text", "vendor/lib.py": "vendor_text",
                 "src/server.key": "key_text", "src/login.py": "login_text"}
        commit(self.repo, "Add files of every kind", {
            **{path: f"{word} = 1\n" for path, word in words.items()},
            "src/login.py": f"login_text = 1\nkey = '{GITHUB}'\n", ".gitignore": "ignored.py\n"})
        drafts = {APP: "draft_text", "src/new.py": "new_text", "src/staged.py": "staged_text",
                  "src/ignored.py": "ignored_text"}
        for path, word in drafts.items():
            write(self.repo, path, f"{word} = 1\n")
        git(self.repo, "add", "src/staged.py")
        self.board(ticket(901, f"The title has {GITHUB}"), ticket(902, "Its body has one", f"It is\n{GITHUB}\n"),
                   ticket(903, "The cut goes through one", "x" * 1980 + f" {GITHUB} is the key"))

        people = {"people_text", "quoted_text"}
        every = [*people, *words.values(), *drafts.values(), GITHUB[:10]]

        def assert_sent(name, expected, **env):
            with self.subTest(name):
                self.assertOnly(expected, every, self.printed(**env))

        private = "src/people.py"
        assert_sent("no path is private", {"app_text", *people})
        assert_sent("the environment says so", {"app_text"}, HARNESS_SENSITIVE_PATHS=private)
        write(self.repo, SETTINGS, settings(HARNESS_SENSITIVE_PATHS=private))
        assert_sent("the settings of the working tree say so", {"app_text"})
        git(self.repo, "commit", "-q", "-m", "Protect the people", "--", SETTINGS)
        write(self.repo, SETTINGS, settings())
        assert_sent("only the committed settings say so", {"app_text"})

    def test_a_protected_golden_document_is_left_out(self):
        secret = f"\nkey = '{GITHUB}'\n"
        texts = {ENTRY: "# Golden\n\nentry_text\n", RULES: "rules_text\n", DESIGN: "design_text\n",
                 "docs/private.md": "private_text\n", "data/notes.md": "notes_text\n", APP: "app_text = 1\n"}
        commit(self.repo, "Add the documents", {
            **texts, SETTINGS: settings(HARNESS_GOLDEN_DOCS="docs/*.md,data/*.md")})
        every = ["entry_text", "rules_text", "design_text", "private_text", "notes_text", "app_text", GITHUB]

        self.assertOnly(set(every) - {"notes_text", GITHUB}, every, self.printed())
        prompt = self.printed(HARNESS_SENSITIVE_PATHS="docs/priv*")
        self.assertOnly({"entry_text", "rules_text", "design_text", "app_text"}, every, prompt)
        self.assertEqual(found(["docs/private.md"], prompt), ["docs/private.md"])
        for path, word in ((ENTRY, "entry_text"), (RULES, "rules_text")):
            with self.subTest("its path is protected", path=path):
                self.assertOnly(set(every) - {"notes_text", GITHUB, word}, every,
                                self.printed(HARNESS_SENSITIVE_PATHS=path))

        commit(self.repo, "Write a key down", {path: texts[path] + secret for path in (RULES, DESIGN)})
        self.assertOnly({"entry_text", "private_text", "app_text"}, every, self.printed())
        commit(self.repo, "Write it somewhere else", {RULES: texts[RULES], ENTRY: texts[ENTRY] + secret})
        self.assertOnly({"rules_text", "private_text", "app_text"}, every, self.printed())

    def test_unreadable_settings_send_nothing(self):
        good = settings(CLAUDE_VERIFY_CMD="make setting_text")
        words = ["entry_text", "rules_text", "app_text", "setting_text"]
        commit(self.repo, "Describe the project", {
            ENTRY: "# Golden\n\nentry_text\n", RULES: "rules_text\n", APP: "app_text = 1\n", SETTINGS: good})
        no_tickets = self.printed()
        self.assertOnly(words, words, no_tickets)
        for name, broken in (("no JSON", good[:-1]), ("env is a list", '{"env": ["setting_text"]}'),
                             ("no object", '["setting_text"]')):
            commit(self.repo, "Break the settings", {SETTINGS: broken})
            for state in ("as committed", "repaired, but not committed"):
                with self.subTest(name, state=state):
                    if state != "as committed":
                        write(self.repo, SETTINGS, good)
                    p = self.run_tool("review", "--print")
                    self.assertEqual((p.returncode, p.stdout), (1, ""), p.stderr)
                    self.assertEqual(len(p.stderr.strip().splitlines()), 1, p.stderr)
                    self.assertRegex(p.stderr, "(?i)settings")
                    self.assertEqual(found(words, p.stderr), [])

        # Without the tickets the rest is there, and the prompt does not look as if there were none.
        commit(self.repo, "Repair the settings", {SETTINGS: good})
        self.board(readable=False)
        for name, env in (("gh fails", {}), ("there is no gh", {"HARNESS_GH": os.path.join(self.tmp, "missing")})):
            with self.subTest(name):
                prompt = self.printed(**env)
                self.assertOnly(words, words, prompt)
                self.assertTrue(prompt != no_tickets, "the prompt does not say that the tickets are missing")
                self.assertRegex(prompt[prompt.index("setting_text"):prompt.index("app_text")], "(?i)ticket")

    # ------------------------------------------------------------ which files
    def test_only_changed_files_after_a_review(self):
        every = ["alpha_text", "bravo_text", "charlie_text", "print('hello')"]
        start = commit(self.repo, "Add three files", {
            "src/a.py": "quoted = 1\nalpha_text = 1\n", "src/b.py": "bravo_text = 1\n",
            "src/c.py": "charlie_text = 1\n"})
        self.assertOnly(every, every, self.printed())      # no review yet: the files that changed last

        self.review(sha=start)
        commit(self.repo, "Change one", {"src/b.py": "bravo_text = 2\n"})
        self.assertOnly({"bravo_text"}, every, self.printed())
        commit(self.repo, "Change another and delete one", {"src/c.py": "charlie_text = 2\n", "src/old.py": None})
        prompt = self.printed()
        self.assertOnly({"bravo_text", "charlie_text"}, every, prompt)
        self.assertLess(prompt.index("charlie_text"), prompt.index("bravo_text"))

        # The file that an open finding names comes first; of its other one nothing is left.
        self.review(finding("It names a file", ON_PAGE, ("src/a.py:1", "quoted = 1"), ("src/old.py:1", "print('old')")),
                    sha=start)
        prompt = self.printed()
        self.assertOnly({"alpha_text", "bravo_text", "charlie_text"}, every, prompt)
        self.assertLess(prompt.index("alpha_text"), prompt.index("charlie_text"))
        self.assertLess(prompt.index("charlie_text"), prompt.index("bravo_text"))

        # The next review moves the commit on.
        self.review()
        self.assertOnly({"alpha_text"}, every, self.printed())

    # ------------------------------------------------------------ the limit
    def assertFits(self, prompt):
        self.assertLessEqual(len(prompt.encode()), LIMIT)
        self.assertEqual(found(["entry_text"], prompt), ["entry_text"])

    def test_the_limit_names_what_is_left_out(self):
        """Every review on the way leaves only what comes after it as changed."""
        commit(self.repo, "Set it up", {ENTRY: "# Golden\n\nentry_text\n",
                                        SETTINGS: settings(HARNESS_GOLDEN_DOCS="docs/*.md")})
        self.review()

        def source(word, size=40_000):
            return sized(f"{word}_start = 1\n# ", size, f"\n{word}_end = 1\n")

        older, newer = [f"old_{n:02}" for n in range(30)], [f"new_{n:02}" for n in range(20)]
        for message, names in (("Add many files", older), ("Add more", newer), ("Add the last", ["last"])):
            commit(self.repo, message, {f"src/{name}.py": source(name) for name in names})
        prompt = self.printed()
        self.assertFits(prompt)
        self.assertGreater(len(prompt.encode()), LIMIT * 2 // 3)
        sent = [name for name in (*older, *newer, "last") if f"{name}_start" in prompt]
        self.assertIn("last", sent)
        self.assertEqual([name for name in sent if f"{name}_end" not in prompt or name in older], [])
        left = [name for name in (*older, *newer) if name not in sent]
        self.assertTrue(re.search(rf"\b{len(left)}\b", prompt), f"the prompt does not say that it left out {len(left)}")
        self.assertEqual(len(found([f"src/{name}.py" for name in left], prompt)), MOST_PATHS)

        with self.subTest("the numbers of many short lines"):
            self.review()
            names = [f"short_{n}" for n in range(10)]
            commit(self.repo, "Add short lines", {f"src/{name}.py": f"{name}_start = 1\n" + "#\n" * 20_000
                                                  for name in names})
            prompt = self.printed()
            self.assertFits(prompt)
            self.assertTrue(found([f"{name}_start" for name in names], prompt))
            self.assertEqual(len(found([f"src/{name}.py" for name in names], prompt)), len(names))

        with self.subTest("many tickets"):
            self.review()
            self.board(*(ticket(1000 + n, f"ticket_{n:03}", "€" * 2000) for n in range(400)))
            prompt = self.printed()
            self.assertFits(prompt)
            self.assertTrue(found([f"ticket_{n:03}" for n in range(400)], prompt))

        with self.subTest("many documents"):
            self.board()
            names = [f"part_{n:02}" for n in range(15)]
            commit(self.repo, "Add documents", {f"docs/{name}.md": sized(f"# Part\n\n{name}_start\n", WHOLE - 1000)
                                                for name in names})
            self.review()
            prompt = self.printed()
            self.assertFits(prompt)
            self.assertTrue(found([f"{name}_start" for name in names], prompt))
            self.assertEqual(len(found([f"docs/{name}.md" for name in names], prompt)), len(names))

        with self.subTest("CLAUDE.md alone is over it"):
            commit(self.repo, "Write everything down", {RULES: sized("# Rules\n\n", LIMIT + 50_000)})
            self.assertFits(self.printed())

    def test_a_large_document_is_sent_by_section(self):
        filler = "€" * 7_000      # 21,000 bytes
        large = "\n".join(["# Large", "", "## Jobs", "jobs_text is about `src/b.py`.", "```", "## no heading", "```",
                           "after_text", filler, "## Times", "A line that goes.", "times_text", filler,
                           "## Pages", "pages_text is about `src/a.py`.", filler, ""])
        small = sized("# Small\n\n## First\nfirst_text\n", WHOLE, "\n## Last\nlast_text\n")
        self.assertEqual((len(small.encode()), len(large) < WHOLE < len(large.encode())), (WHOLE, True))
        commit(self.repo, "Add two documents", {
            "docs/large.md": large, "docs/small.md": small, "src/a.py": "alpha = 1\n", "src/b.py": "bravo = 1\n",
            SETTINGS: settings(HARNESS_GOLDEN_DOCS="docs/*.md")})
        self.review()
        commit(self.repo, "Change a file", {"src/b.py": "bravo = 2\n"})

        every = ["first_text", "last_text", "jobs_text", "after_text", "times_text", "pages_text"]
        whole = {"first_text": line_of("first_text", small), "last_text": line_of("last_text", small)}

        def assert_sections(document, *words):
            prompt = self.printed()
            self.assertOnly({*whole, *words}, every, prompt)
            self.assertEqual({word: numbers(word, prompt) for word in (*whole, *words)},
                             {**{word: {line} for word, line in whole.items()},
                              **{word: {line_of(word, document)} for word in words}})

        assert_sections(large, "jobs_text", "after_text")
        # A section that lost a line has changed; the one below it has only moved.
        shorter = large.replace("A line that goes.\n", "")
        commit(self.repo, "Take a line out", {"docs/large.md": shorter})
        assert_sections(shorter, "jobs_text", "after_text", "times_text")


if __name__ == "__main__":
    unittest.main()
