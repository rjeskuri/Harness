"""Tests for the patterns in bugs.md (ticket #867): `harness-bugs group --print|--answer`, `show` and `list`.

    python3 -m unittest discover -s plugins/harness/tests -p test_bugs_patterns.py

START and the example answer are those of the ticket. The file is compared by its sections, each the lines at its top
in order and its bug lines in any order, so blank lines and the place of a new section are free. A refusal must not be
argparse's `invalid choice`: that would pass while the command does not exist.

Left open (not pinned): the words of a refusal beyond what it is about, which eight lines are a pattern's examples,
the order among new patterns, `why` for a pattern of one ticket, and whether a title over two lines is refused or
joined.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import unittest

sys.dont_write_bytecode = True

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from bugs_support import DAY, NEXT_DAY, BugsTest, setUpModule, tearDownModule  # noqa: E402,F401

TITLE = "A scheduled step stops and nobody is told"
CHANGE = "Every scheduled job reports its own failure in the notification."
NEW_TITLE = "Missing input counts as a pass"
NEW_CHANGE = "A check that cannot read its input fails."
OPEN = "## Not grouped"
ONE = f"## 1. {TITLE}"
TWO = f"## 2. {NEW_TITLE}"
INTRO = ['# Bugs', 'One line per bug: the kind of mistake first, then what goes wrong. To add one by hand, write '
         '`- <text>` under "Not grouped".']
PRIVATE_TEXT = "A timer is removed by an update, so the step never runs again."
START = f"""{INTRO[0]}

{INTRO[1]}

Grouped: 2026-12-27T08:31:04Z, open 5b1e77a0

{ONE}

Change: {CHANGE}

- A nightly job points at a folder that moved, so it fails unseen. [1a2b3c01 2026-12-20 #101 review at bin/nightly:12]
- A job ends with an error that only its log holds, so nobody looks. [1a2b3c02 2026-12-21 #102 at bin/nightly:40]
- {PRIVATE_TEXT} [1a2b3c03 2026-12-22 #102 private]

{OPEN}

- A missing report counts as a pass, so a check that never ran is green. [1a2b3c04 2026-12-23 #103 review at bin/gate:8]
- An empty list of checks counts as all green. [1a2b3c05 2026-12-23 #103 review at bin/gate:30]
- A file that cannot be read counts as no problem. [1a2b3c06 2026-12-24 #104 review at bin/scan:5]
- A watchdog dies and no message is sent. [1a2b3c07 2026-12-24 #105 review at bin/watch:77]
- A date is compared as text, so the order is wrong. [1a2b3c08 2026-12-24 #106 review at bin/report:19]
"""
LINE = {n: next(x for x in START.splitlines() if f"[1a2b3c{n:02d} " in x) for n in range(1, 9)}
TEXT = {n: line[2:line.index(" [1a2b3c")] for n, line in LINE.items()}
TICKET = {1: 101, 2: 102, 3: 102, 4: 103, 5: 103, 6: 104, 7: 105, 8: 106}
UNKNOWN = "deadbeef"

EXAMPLE = [(7, 1), (4, "a"), (5, "a"), (6, "a"), (8, None)]
NEW = [{"key": "a", "title": NEW_TITLE, "change": NEW_CHANGE}]
SUMMARY = "4 lines grouped, 1 new pattern (2), 1 line left open"
GROUPED = {ONE: ([f"Change: {CHANGE}"], [LINE[n] for n in (1, 2, 3, 7)]),
           TWO: ([f"Change: {NEW_CHANGE}"], [LINE[n] for n in (4, 5, 6)]),
           OPEN: ([], [LINE[8]])}


def bug(n):
    return n if isinstance(n, str) else f"1a2b3c{n:02d}"


def reply(lines, new=NEW):
    """The grouper's answer: `lines` as (line, pattern) pairs, a line by its number in START or its id."""
    return {"lines": [{"id": bug(n), "pattern": pattern} for n, pattern in lines], "new": list(new)}


def named(key="a", title=NEW_TITLE, change=NEW_CHANGE):
    return {"key": key, "title": title, "change": change}


def grouped_line(now, *open_ids):
    """The head's line after a grouping at `now` that left `open_ids` open."""
    digest = hashlib.sha256("\n".join(sorted(bug(n) for n in open_ids)).encode("utf-8")).hexdigest()[:8]
    return f"Grouped: {now}, open {digest}"


def ungrouped_file(lines):
    return f"{INTRO[0]}\n\n{INTRO[1]}\n\n{OPEN}\n\n" + "".join(f"{line}\n" for line in lines)


class Patterns(BugsTest):
    # ------------------------------------------------------------ helpers
    def answer(self, reply_):
        """The path of a file that holds the answer, a text as it is and anything else as JSON."""
        path = os.path.join(self.tmp, "answer.json")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(reply_ if isinstance(reply_, str) else json.dumps(reply_))
        return path

    def group(self, reply_, *args, **kw):
        """`group --answer --json`, which must be accepted; what it prints."""
        return json.loads(self.ok("group", "--answer", self.answer(reply_), "--json", *args, **kw))

    def assertRefused(self, reply_, *args):
        """The answer is refused in one line, returned, and the file keeps its bytes."""
        before = self.read()
        err = self.refused("group", "--answer", self.answer(reply_), *args)
        self.assertEqual(self.read(), before)
        return err

    def parts(self):
        """(the head's lines, {heading: (the lines at its top, its bug lines sorted)})."""
        head, sections, into = [], {}, None
        for line in self.read().decode("utf-8").splitlines():
            if line.startswith("## "):
                self.assertNotIn(line, sections)
                into = sections[line] = ([], [])
            elif line and into is None:
                head.append(line)
            elif line:
                into[line.startswith("- ")].append(line)
        return head, {heading: (top, sorted(bugs)) for heading, (top, bugs) in sections.items()}

    def assertSections(self, expected):
        self.assertEqual(self.parts()[1], {heading: (top, sorted(bugs)) for heading, (top, bugs) in expected.items()})

    # ------------------------------------------------------------ an answer
    def test_an_answer_groups_the_open_lines(self):
        self.write(START)
        out = self.ok("group", "--answer", self.answer(reply(EXAMPLE)))
        self.assertEqual(out.strip(), SUMMARY)
        self.assertSections(GROUPED)
        self.assertEqual(self.parts()[0], [*INTRO, grouped_line(DAY, 8)])
        after = self.read()

        self.write(START)
        self.assertEqual(self.group(reply(EXAMPLE)),
                         {"grouped": 4, "new_patterns": [2], "open": 1, "skipped": 0, "left_out": []})
        self.assertEqual(self.read(), after)

    def test_lines_not_mentioned_and_the_next_number(self):
        """The highest number is 4, though there is one pattern; a pattern that is left out takes no number."""
        four = f"## 4. {TITLE}"
        self.write(START.replace(ONE, four))
        out = self.group(reply([(7, "b"), (8, "b"), (4, "a"), (5, "a"), (6, "a")],
                               [named("b", "Too few lines", "Nothing yet."), *NEW]))
        self.assertEqual(out, {"grouped": 3, "new_patterns": [5], "open": 2, "skipped": 0,
                               "left_out": [{"title": "Too few lines", "why": "2 lines, at least 3 needed"}]})
        five = {four: ([f"Change: {CHANGE}"], [LINE[n] for n in (1, 2, 3)]),
                f"## 5. {NEW_TITLE}": ([f"Change: {NEW_CHANGE}"], [LINE[n] for n in (4, 5, 6)])}
        self.assertSections({**five, OPEN: ([], [LINE[7], LINE[8]])})

        # Neither line is mentioned the next time, then only one of them.
        self.write(START.replace(ONE, four))
        out = self.group(reply([(4, "a"), (5, "a"), (6, "a")]))
        self.assertEqual((out["grouped"], out["new_patterns"], out["open"]), (3, [5], 2))
        self.assertSections({**five, OPEN: ([], [LINE[7], LINE[8]])})
        out = self.group(reply([(8, 5)], []))
        self.assertEqual((out["grouped"], out["new_patterns"], out["open"]), (1, [], 1))
        self.assertEqual(self.parts()[1][OPEN], ([], [LINE[7]]))

    def test_the_grouped_line_names_the_time_and_the_open_lines(self):
        # A file that was never grouped, its open lines not in the order of their ids.
        self.write(ungrouped_file(LINE[n] for n in (8, 5, 7, 4, 6)))
        self.group(reply([(4, "a"), (5, "a"), (6, "a")]))
        self.assertEqual(self.parts()[0], [*INTRO, grouped_line(DAY, 7, 8)])

        # The next grouping replaces it. The SHA-256 of nothing starts with e3b0c442.
        self.group(reply([(7, 1), (8, 1)], []), now=NEXT_DAY)
        self.assertEqual(self.parts()[0], [*INTRO, f"Grouped: {NEXT_DAY}, open e3b0c442"])
        self.assertEqual(self.parts()[1][OPEN], ([], []))

    def test_a_bad_answer_changes_nothing(self):
        github = "gh" + "p_" + "aB3" * 12
        self.write(START)
        no_title, no_change = named(), named()
        del no_title["title"], no_change["change"]
        rows = [  # the reason, the answer, what its one line is about
            ("not JSON", "Here are the patterns: a, b", ""),
            ("cut short", json.dumps(reply(EXAMPLE))[:-20], ""),
            ("a list", [1, 2], ""),
            ("a number that does not exist", reply([*EXAMPLE[1:], (7, 9)]), r"\b9\b"),
            ("a key that does not exist", reply([*EXAMPLE[1:], (7, "zz")]), r"\bzz\b"),
            ("no title", reply(EXAMPLE, [no_title]), "title"),
            ("a blank title", reply(EXAMPLE, [named(title="  ")]), "title"),
            ("a long title", reply(EXAMPLE, [named(title="x" * 81)]), "title"),
            ("a secret-shaped title", reply(EXAMPLE, [named(title=f"The log prints {github}")]), "title"),
            ("no change", reply(EXAMPLE, [no_change]), "change"),
            ("a blank change", reply(EXAMPLE, [named(change="")]), "change"),
            ("a long change", reply(EXAMPLE, [named(change="x" * 601)]), "change"),
            ("a secret-shaped change", reply(EXAMPLE, [named(change=f"Do not print {github}")]), "change"),
        ]
        for name, reply_, about in rows:
            with self.subTest(name):
                err = self.assertRefused(reply_)
                self.assertRegex(err, f"(?i){about}")
                self.assertNotIn("invalid choice", err)
                self.assertNotIn(github, err)

        # The longest title and change that are accepted.
        self.group(reply(EXAMPLE, [named(title="x" * 80, change="y" * 600)]))
        self.assertEqual(self.parts()[1]["## 2. " + "x" * 80][0], ["Change: " + "y" * 600])

    def test_a_text_over_two_lines_cannot_break_the_file(self):
        for name, new in (("title", named(title=f"Missing input\n{OPEN}")),
                          ("change", named(change="It fails.\n\n- A line that nobody wrote"))):
            with self.subTest(name):
                self.write(START)
                before = self.read()
                p = self.run_tool("group", "--answer", self.answer(reply(EXAMPLE, [new])))
                if p.returncode:
                    self.assertEqual(self.read(), before)
                self.assertCountEqual([row["text"] for row in self.lines()], TEXT.values())

    def test_a_mistyped_id_costs_one_line(self):
        self.write(START)
        out = self.ok("group", "--answer", self.answer(reply([(UNKNOWN, "a"), *EXAMPLE, (8, 1)])))
        self.assertEqual(out.strip(), f"{SUMMARY}, 2 skipped")
        self.assertSections(GROUPED)

        # A line that is in a pattern was not offered: it stays where it is.
        self.write(START)
        out = self.group(reply([*EXAMPLE, (1, "a")]))
        self.assertEqual((out["grouped"], out["open"], out["skipped"]), (4, 1, 1))
        self.assertSections(GROUPED)

        self.write(START)
        self.assertNotIn("invalid choice", self.assertRefused(reply([(UNKNOWN, "a"), ("0badc0de", 1)])))

    def test_a_small_new_pattern_is_left_out(self):
        def noted(n, day, ticket=None):
            return f"- Bug number {n}. [{bug(n)} 2026-12-{day}{f' #{ticket}' if ticket else ''}]"

        rows = [  # the case, each line's day and ticket, whether they are a pattern
            ("two lines", [(20, 101), (21, 102)], False),
            ("three lines of one ticket", [(20, 101), (21, 101), (22, 101)], False),
            ("three lines of two tickets", [(20, 101), (20, 101), (20, 102)], True),
            ("no ticket, one day", [(20, None), (20, None), (20, None)], False),
            ("no ticket, two days", [(20, None), (20, None), (21, None)], True),
            ("one ticket and a line without", [(20, 101), (20, 101), (20, None)], True),
        ]
        for name, marks, accepted in rows:
            with self.subTest(name):
                lines = [noted(n, *mark) for n, mark in enumerate(marks, 1)]
                every = list(range(1, len(lines) + 1))
                self.write(ungrouped_file(lines))
                out = self.group(reply([(n, "a") for n in every]))
                if accepted:
                    self.assertEqual(out, {"grouped": 3, "new_patterns": [1], "open": 0, "skipped": 0, "left_out": []})
                    self.assertSections({f"## 1. {NEW_TITLE}": ([f"Change: {NEW_CHANGE}"], lines), OPEN: ([], [])})
                    continue
                self.assertEqual((out["grouped"], out["new_patterns"], out["open"]), (0, [], len(lines)))
                self.assertEqual([left["title"] for left in out["left_out"]], [NEW_TITLE])
                self.assertTrue(out["left_out"][0]["why"].strip())
                self.assertSections({OPEN: ([], lines)})
                self.assertEqual(self.parts()[0][-1], grouped_line(DAY, *every))
                p = self.run_tool("group", "--answer", self.answer(reply([(n, "a") for n in every])))
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertIn(NEW_TITLE, p.stdout + p.stderr)

        # A line named twice counts once.
        self.write(ungrouped_file([noted(1, 20, 101), noted(2, 20, 102)]))
        out = self.group(reply([(1, "a"), (2, "a"), (2, "a")]))
        self.assertEqual((out["new_patterns"], out["open"], out["skipped"]), ([], 2, 1))

    def test_fresh_starts_again(self):
        self.write(START.replace(ONE, f"## 4. {TITLE}"))
        nobody = named("b", "Nobody hears of a failure", "Each job reports.")
        fresh = reply([(4, "a"), (5, "a"), (6, "a"), (1, "b"), (2, "b"), (7, "b"), (3, None)], [*NEW, nobody])
        for name, reply_ in (
                ("nothing new", reply([(n, None) for n in range(1, 9)], [])),
                ("no line either", reply([], [])),
                ("only a small pattern", reply([(4, "a"), (5, "a")])),
                ("a pattern that --fresh drops", reply([*EXAMPLE[1:], (7, 4)]))):
            with self.subTest(name):
                self.assertNotIn("invalid choice", self.assertRefused(reply_, "--fresh"))

        out = self.group(fresh, "--fresh")
        self.assertEqual(sorted(out.pop("new_patterns")), [1, 2])
        self.assertEqual(out, {"grouped": 6, "open": 2, "skipped": 0, "left_out": []})
        head, sections = self.parts()
        self.assertEqual(head[-1], grouped_line(DAY, 3, 8))
        self.assertEqual(sections.pop(OPEN), ([], sorted([LINE[3], LINE[8]])))
        self.assertEqual(sorted(heading[:6] for heading in sections), ["## 1. ", "## 2. "])
        self.assertEqual({heading[6:]: section for heading, section in sections.items()},
                         {NEW_TITLE: ([f"Change: {NEW_CHANGE}"], sorted(LINE[n] for n in (4, 5, 6))),
                          nobody["title"]: ([f"Change: {nobody['change']}"], sorted(LINE[n] for n in (1, 2, 7)))})

    # ------------------------------------------------------------ the request
    def request(self, *args, **kw):
        """`group --print`'s JSON."""
        return json.loads(self.ok("group", "--print", *args, **kw))

    def test_print_gives_the_existing_patterns_and_the_open_lines(self):
        def offered(*numbers):
            return [{"id": bug(n), "text": TEXT[n], "ticket": TICKET[n]} for n in numbers]

        self.write(START)
        before = self.read()
        out = self.request()
        self.assertEqual(set(out), {"patterns", "lines"})
        self.assertCountEqual(out["lines"], offered(4, 5, 6, 7, 8))
        self.assertEqual(len(out["patterns"]), 1)
        self.assertCountEqual(out["patterns"][0].pop("examples"), [TEXT[1], TEXT[2], TEXT[3]])
        self.assertEqual(out["patterns"], [{"number": 1, "title": TITLE, "change": CHANGE}])

        out = self.request("--fresh")
        self.assertEqual(out["patterns"], [])
        self.assertCountEqual(out["lines"], offered(*range(1, 9)))
        self.assertEqual(self.read(), before)

        # A pattern of ten lines gives eight of them.
        more = {f"Bug number {n}.": f"- Bug number {n}. [{bug(n)} 2026-12-20 #{n}]" for n in range(20, 27)}
        self.write(START.replace(LINE[3], "\n".join([LINE[3], *more.values()])))
        examples = self.request()["patterns"][0]["examples"]
        self.assertEqual(len(set(examples)), 8)
        self.assertEqual(len(examples), 8)
        self.assertLessEqual(set(examples), {TEXT[1], TEXT[2], TEXT[3], *more})

    def test_a_line_written_by_hand_gets_an_id_first(self):
        typed = "A flag is read twice."
        self.write(f"{START}- {typed}\n")
        hand = [row for row in self.request()["lines"] if row["text"] == typed]
        self.assertEqual(len(hand), 1)
        self.assertRegex(hand[0]["id"], r"\A[0-9a-f]{8}\Z")
        self.assertIsNone(hand[0]["ticket"])
        self.assertIn(f"- {typed} [{hand[0]['id']} 2026-12-29]", self.parts()[1][OPEN][1])
        self.assertIn(hand[0], self.request(now=NEXT_DAY)["lines"])

        self.write(f"{START}- {typed}\n")
        self.assertEqual(self.group(reply(EXAMPLE), now=NEXT_DAY)["open"], 2)
        given = next(row["id"] for row in self.lines() if row["text"] == typed)
        self.assertSections({**GROUPED, OPEN: ([], [LINE[8], f"- {typed} [{given} 2026-12-30]"])})
        self.assertEqual(self.parts()[0][-1], grouped_line(NEXT_DAY, 8, given))

    def test_group_alone_names_its_two_options(self):
        self.write(START)
        before = self.read()
        for args in ((), ("--fresh",)):
            with self.subTest(args=args):
                err = self.refused("group", *args)
                self.assertIn("--print", err)
                self.assertIn("--answer", err)
                self.assertEqual(self.read(), before)

    # ------------------------------------------------------------ the file with patterns
    def test_a_grouped_review_line_is_not_noted_again(self):
        def finding(body, pattern):
            return {"path": "bin/nightly", "line": 3, "severity": "high", "body": body, "pattern": pattern}

        def record(blocking, dismissed=()):
            key = hashlib.sha1(self.repo.encode()).hexdigest()[:12]
            folder = os.path.join(self.home, ".claude", "harness", "repos", key, "reviews", "12")
            os.makedirs(folder, exist_ok=True)
            rnd = {"round": 1, "at": "2026-12-28T10:00:00Z", "head": "a" * 40, "base": "b" * 40, "pr": None,
                   "review_id": None, "blocking": blocking, "low": [], "outside": [], "dismissed": list(dismissed)}
            with open(os.path.join(folder, "rounds.json"), "w", encoding="utf-8") as fh:
                json.dump([rnd], fh)

        def line(f, private=""):
            id_ = hashlib.sha256(f"12\n{f['body']}".encode("utf-8")).hexdigest()[:8]
            return f"- {f['pattern']} [{id_} 2026-12-28 #12 review{private} at bin/nightly:3]", id_

        a = finding("The job stops at line 3. No message.", "A job stops and no message is sent.")
        b = finding("The date is local. It should be UTC.", "A date is taken in the local zone.")
        top = [f"Change: {CHANGE}"]
        old, still_open = [LINE[n] for n in (1, 2, 3)], [LINE[n] for n in range(4, 9)]
        self.write(START)
        record([a])
        self.ok("sync")
        self.assertSections({ONE: (top, old), OPEN: ([], [*still_open, line(a)[0]])})
        self.group(reply([(line(a)[1], 1)], []))
        self.assertSections({ONE: (top, [*old, line(a)[0]]), OPEN: ([], still_open)})

        self.write(self.read().decode("utf-8").replace(line(a)[0], line(a, " private")[0]))
        record([a, b])
        self.ok("sync")
        self.assertSections({ONE: (top, [*old, line(a, " private")[0]]), OPEN: ([], [*still_open, line(b)[0]])})

        record([b], [dict(a, why="out of scope")])
        self.ok("sync")
        self.assertSections({ONE: (top, old), OPEN: ([], [*still_open, line(b)[0]])})

    def test_a_pattern_keeps_the_keys_it_has(self):
        keys = [f"Change: {CHANGE}", "Plan: #900", "Checked: 2026-12-28 it still happens"]
        text = START.replace(keys[0], "\n".join(keys))
        self.write(text)
        self.group(reply(EXAMPLE))
        self.assertSections({**GROUPED, ONE: (keys, GROUPED[ONE][1])})
        added = self.add("The next bug")
        self.assertSections({**GROUPED, ONE: (keys, GROUPED[ONE][1]),
                             OPEN: ([], [LINE[8], f"- The next bug [{added} 2026-12-29]"])})

        # Anything else in a pattern still stops the tool, with the line's number.
        self.write(text.replace(LINE[2], f"some stray words\n{LINE[2]}"))
        number = self.read().decode("utf-8").splitlines().index("some stray words") + 1
        self.assertRegex(self.refused("list"), rf"\b{number}\b")
        self.assertRegex(self.assertRefused(reply(EXAMPLE)), rf"\b{number}\b")

    def test_list_puts_the_largest_pattern_first(self):
        second = "\n".join([TWO, "", f"Change: {NEW_CHANGE}", "", *(LINE[n] for n in (4, 5, 6, 7))])
        self.write(START.split(OPEN)[0] + f"{second}\n\n{OPEN}\n\n{LINE[8]}\n")
        shown = self.ok("list")
        places = [shown.index(text) for text in (NEW_TITLE, TITLE, TEXT[8])]
        self.assertEqual(places, sorted(places), shown)
        for n in LINE:
            self.assertIn(bug(n), shown)

        data = json.loads(self.ok("list", "--json"))
        self.assertCountEqual(data["patterns"], [
            {"number": 1, "title": TITLE, "change": CHANGE, "count": 3, "tickets": 2, "private": 1},
            {"number": 2, "title": NEW_TITLE, "change": NEW_CHANGE, "count": 4, "tickets": 3, "private": 0}])
        self.assertEqual({row["id"]: row["pattern"] for row in data["lines"]},
                         {bug(n): 1 if n < 4 else 2 if n < 8 else None for n in LINE})

    def test_show_and_public(self):
        self.write(START)
        shown = self.ok("show", "1")
        for text in (TITLE, CHANGE, TEXT[1], TEXT[2], PRIVATE_TEXT, "1 private"):
            self.assertIn(text, shown)
        self.assertNotIn(TEXT[7], shown)
        shown = self.ok("show", "1", "--public")
        for text in (TITLE, CHANGE, TEXT[1], TEXT[2], "1 private"):
            self.assertIn(text, shown)
        self.assertNotIn(PRIVATE_TEXT, shown)

        entry = {"number": 1, "title": TITLE, "change": CHANGE, "count": 3, "tickets": 2, "private": 1}
        data = json.loads(self.ok("show", "1", "--json"))
        self.assertCountEqual([row["text"] for row in data.pop("lines")], [TEXT[1], TEXT[2], TEXT[3]])
        self.assertEqual(data, entry)
        out = self.ok("show", "1", "--public", "--json")
        self.assertNotIn(PRIVATE_TEXT, out)
        self.assertEqual(json.loads(out)["private"], 1)
        self.assertNotIn("invalid choice", self.refused("show", "9"))

        # Every line private: the title and the change would tell what they hide. The owner still sees them.
        self.write(START.replace("#101 review at", "#101 review private at").replace("#102 at", "#102 private at"))
        for args in (("--public",), ("--public", "--json")):
            with self.subTest(args=args):
                p = self.run_tool("show", "1", *args)
                said = (p.stdout + p.stderr).strip()
                self.assertEqual(p.returncode, 1, said)
                self.assertRegex(said, r"\A.*pattern 1 is private\Z")
                self.assertNotIn(TITLE, said)
                self.assertNotIn(CHANGE, said)
        shown = self.ok("show", "1")
        for text in (TITLE, CHANGE, TEXT[1], "3 private"):
            self.assertIn(text, shown)


if __name__ == "__main__":
    unittest.main()
