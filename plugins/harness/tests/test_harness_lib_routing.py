"""Tests for plugins/harness/lib/harness_lib/routing.py (ticket #173, epic #172): the routing
settings, the tier rubric and each stage's route, in one module so harness-board,
harness-work and harness-pr agree.

- label_tier (ticket #239): "size:S and risk:low and type not bug gives sonnet; everything else
  gives opus" (size:L and risk:high give opus too, at effort xhigh; the labels never give fable),
  checked for every type, size and risk, None included, against an oracle written here plus
  pinned literal cases; review_label_tier: opus for every risk.
- load_routing(main): defaults with no environment and no settings file; the environment when
  not blank, else <main>/.claude/settings.json's env; settings.local.json never read; values
  stripped and matched case-insensitively; an invalid value ignored with exactly one problem
  line naming the key, the value and the allowed values.
- code_route / review_route: the dicts of the ticket's examples, plus tables over tiers, risks
  and overrides. #239: a code route from the labels carries effort xhigh for size:L or
  risk:high (HARNESS_CODE_EFFORT wins when set; a HARNESS_CODE_TIER override replaces the labels'
  effort along with their tier); a review route from the labels carries xhigh for risk:high; a
  fable review (only ever from HARNESS_REVIEW_TIER) carries xhigh; nothing routes to fable unless
  a setting names it.
- Module: the constants, and only the standard library and harness_lib imported.

Run: python3 -m unittest plugins/harness/tests/test_harness_lib_routing.py -v
"""

from __future__ import annotations

import ast
import importlib
import importlib.util
import itertools
import json
import os
import re
import shutil
import sys
import sysconfig
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True

TESTS = Path(__file__).resolve().parent
PLUGIN = TESTS.parent
LIB = PLUGIN / "lib"
ROUTING_PY = LIB / "harness_lib" / "routing.py"

SETTINGS = (  # the four routing settings load_routing reads
    "HARNESS_CODE_TIER",
    "HARNESS_CODE_EFFORT",
    "HARNESS_REVIEW_TIER",
    "HARNESS_WAVE_REVIEW",
)
# #443 removed ultrareview: a settings file or environment that still names it is ignored, with no problem line.
RETIRED = ("HARNESS_ULTRAREVIEW",)
TIERS = ("sonnet", "opus", "fable")
EFFORTS = ("low", "medium", "high", "xhigh", "max")

DEFAULTS = {
    "code_tier": None,
    "code_effort": None,
    "review_tier": None,
    "wave_tier": None,
    "wave_effort": None,
    "problems": [],
}
OKINAWA_ENV = {
    "HARNESS_CODE_TIER": "opus",
    "HARNESS_CODE_EFFORT": "xhigh",
    "HARNESS_REVIEW_TIER": "opus",
    "HARNESS_ULTRAREVIEW": "off",  # still in older settings files; ignored since #443
    "HARNESS_WAVE_REVIEW": "fable",
}
OKINAWA = {
    "code_tier": "opus",
    "code_effort": "xhigh",
    "review_tier": "opus",
    "wave_tier": "fable",
    "wave_effort": "xhigh",
    "problems": [],
}


def load_routing_module():
    """harness_lib.routing imported from the checkout's lib/, as a tool's prologue would."""
    lib = str(LIB)
    if lib not in sys.path:
        sys.path.insert(0, lib)
    return importlib.import_module("harness_lib.routing")


def expected_label_tier(kind, size, risk):
    """#239: `size:S` and `risk:low` and type not `bug` gives `sonnet`; everything else gives `opus`
    (`size:L` and `risk:high` included: no label gives `fable`)."""
    if size == "S" and risk == "low" and kind != "bug":
        return "sonnet"
    return "opus"


def expected_label_effort(kind, size, risk):
    """#239: the labels' code effort: `xhigh` for `size:L` or `risk:high`, else `high` (#848)."""
    return "xhigh" if size == "L" or risk == "high" else "high"


def expected_review_effort(risk):
    """#239: the labels' review effort: `xhigh` for `risk:high`, else `high` (#848; the tier is always opus)."""
    return "xhigh" if risk == "high" else "high"


class RoutingCase(unittest.TestCase):
    """A temporary main checkout, and an environment with no HARNESS_* routing keys."""

    def setUp(self):
        self.main = Path(tempfile.mkdtemp(prefix="harness-routing-main-")).resolve()
        self.addCleanup(shutil.rmtree, str(self.main), True)
        patcher = mock.patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        for key in SETTINGS + RETIRED:
            os.environ.pop(key, None)
        self.routing = load_routing_module()

    def write_settings(self, env, name="settings.json"):
        claude = self.main / ".claude"
        claude.mkdir(exist_ok=True)
        (claude / name).write_text(json.dumps({"env": env}), encoding="utf-8")

    def load(self):
        return self.routing.load_routing(str(self.main))


class LabelTier(RoutingCase):
    def test_rubric_for_every_combination(self):
        # any name but "bug" is an ordinary kind, so kinds outside the board's labels count too
        kinds = ("task", "bug", "chore", "refactor", "feature", "docs", "spike", "", "unknown", "epic")
        sizes = ("S", "M", "L", None)
        risks = ("low", "medium", "high", None)
        seen = set()
        for kind, size, risk in itertools.product(kinds, sizes, risks):
            with self.subTest(kind=kind, size=size, risk=risk):
                got = self.routing.label_tier(kind, size, risk)
                self.assertEqual(got, expected_label_tier(kind, size, risk))
                self.assertNotEqual(got, "fable")
                seen.add(got)
        self.assertEqual(seen, {"sonnet", "opus"})  # the labels give sonnet or opus, never fable

    def test_rubric_pinned_cases(self):
        cases = [
            ("task", "S", "low", "sonnet"),
            ("chore", "S", "low", "sonnet"),
            ("refactor", "S", "low", "sonnet"),
            ("bug", "S", "low", "opus"),  # a bug is never sonnet
            ("task", "S", "high", "opus"),  # risk:high beats size:S: opus (at xhigh), not fable
            ("task", "L", "low", "opus"),  # size:L beats risk:low: opus (at xhigh), not fable
            ("bug", "L", "high", "opus"),
            ("task", "M", "low", "opus"),
            ("task", "M", "high", "opus"),
            ("task", "S", None, "opus"),  # an unlabelled risk is not risk:low
            ("task", None, "low", "opus"),  # an unlabelled size is not size:S
            ("task", None, None, "opus"),
            ("bug", None, "high", "opus"),
            ("task", "L", None, "opus"),
            # any kind but "bug" is sonnet at S/low, whatever its name
            ("docs", "S", "low", "sonnet"),
            ("spike", "S", "low", "sonnet"),
            ("", "S", "low", "sonnet"),
            ("unknown", "S", "low", "sonnet"),
            ("docs", "S", "high", "opus"),
            ("spike", "M", "low", "opus"),
            ("unknown", "L", "low", "opus"),
        ]
        for kind, size, risk, want in cases:
            with self.subTest(kind=kind, size=size, risk=risk):
                self.assertEqual(self.routing.label_tier(kind, size, risk), want)

    def test_review_label_tier_is_opus_for_every_risk(self):
        # #239: risk:high no longer gives a Fable review; it gives Opus (at xhigh, see review_route)
        for risk in ("high", "low", "medium", None, ""):
            with self.subTest(risk=risk):
                self.assertEqual(self.routing.review_label_tier(risk), "opus")


class LoadRouting(RoutingCase):
    def test_defaults_without_settings(self):
        self.assertEqual(self.load(), DEFAULTS)

    def test_defaults_with_settings_that_name_no_routing_key(self):
        self.write_settings({"HARNESS_TEST_PATTERNS": "tests/**", "OTHER": "x"})
        self.assertEqual(self.load(), DEFAULTS)

    def test_main_may_be_a_path(self):
        self.write_settings(OKINAWA_ENV)
        self.assertEqual(self.routing.load_routing(self.main), OKINAWA)

    def test_okinawa_settings_from_the_settings_file(self):
        self.write_settings(OKINAWA_ENV)
        self.assertEqual(self.load(), OKINAWA)

    def test_each_key_alone_from_the_file(self):
        cases = [
            ("HARNESS_CODE_TIER", "sonnet", {"code_tier": "sonnet"}),
            ("HARNESS_CODE_TIER", "fable", {"code_tier": "fable"}),
            ("HARNESS_CODE_EFFORT", "low", {"code_effort": "low"}),
            ("HARNESS_CODE_EFFORT", "max", {"code_effort": "max"}),
            ("HARNESS_REVIEW_TIER", "sonnet", {"review_tier": "sonnet"}),
            ("HARNESS_REVIEW_TIER", "fable", {"review_tier": "fable"}),
            ("HARNESS_ULTRAREVIEW", "on", {}),  # #443: no key any more, so nothing changes
            ("HARNESS_ULTRAREVIEW", "off", {}),
            ("HARNESS_WAVE_REVIEW", "sonnet", {"wave_tier": "sonnet", "wave_effort": "xhigh"}),
            ("HARNESS_WAVE_REVIEW", "opus", {"wave_tier": "opus", "wave_effort": "xhigh"}),
        ]
        for key, value, changes in cases:
            with self.subTest(key=key, value=value):
                self.write_settings({key: value})
                want = dict(DEFAULTS)
                want.update(changes)
                self.assertEqual(self.load(), want)

    def test_every_tier_and_effort_is_accepted(self):
        for tier in TIERS:
            for key, field in (("HARNESS_CODE_TIER", "code_tier"), ("HARNESS_REVIEW_TIER", "review_tier"),
                               ("HARNESS_WAVE_REVIEW", "wave_tier")):
                with self.subTest(key=key, value=tier):
                    self.write_settings({key: tier})
                    got = self.load()
                    self.assertEqual(got[field], tier)
                    self.assertEqual(got["problems"], [])
        for effort in EFFORTS:
            with self.subTest(effort=effort):
                self.write_settings({"HARNESS_CODE_EFFORT": effort})
                got = self.load()
                self.assertEqual(got["code_effort"], effort)
                self.assertEqual(got["problems"], [])

    def test_ultrareview_is_no_setting_and_any_value_of_it_is_ignored(self):
        """#443: load_routing has no `ultrareview` key, and HARNESS_ULTRAREVIEW, in the settings file or the
        environment, with a value the old switch took, an invalid one, a blank one or a non-text JSON value, changes
        nothing and adds no problem line."""
        texts = ("on", "1", "true", "yes", "off", "0", "false", "no", "OFF", " Yes ", "maybe", "fable", "", "  ")
        for value in texts + (0, 1, 2.5, True, False, None, ["off"], {"on": 1}):
            with self.subTest(source="file", value=value):
                self.write_settings({"HARNESS_ULTRAREVIEW": value})
                got = self.load()
                self.assertNotIn("ultrareview", got)
                self.assertEqual(got, DEFAULTS)
        self.write_settings({})
        for value in texts:
            with self.subTest(source="environment", value=value):
                os.environ["HARNESS_ULTRAREVIEW"] = value
                try:
                    got = self.load()
                finally:
                    del os.environ["HARNESS_ULTRAREVIEW"]
                self.assertNotIn("ultrareview", got)
                self.assertEqual(got, DEFAULTS)

    def test_ultrareview_beside_the_other_keys_leaves_them_as_they_are(self):
        """The other keys load as without it, their own problems included; it adds none and no key of its own."""
        cases = [
            (OKINAWA_ENV, OKINAWA),
            ({"HARNESS_REVIEW_TIER": "fable", "HARNESS_ULTRAREVIEW": "maybe"}, dict(DEFAULTS, review_tier="fable")),
            ({"HARNESS_CODE_TIER": "gpt", "HARNESS_ULTRAREVIEW": "sometimes"},
             dict(DEFAULTS, problems=["HARNESS_CODE_TIER='gpt' is not one of sonnet, opus, fable; ignored"])),
            ({"HARNESS_WAVE_REVIEW": "opus", "HARNESS_ULTRAREVIEW": "on"},
             dict(DEFAULTS, wave_tier="opus", wave_effort="xhigh")),
        ]
        for env, want in cases:
            with self.subTest(env=env):
                self.write_settings(env)
                self.assertEqual(self.load(), want)
                os.environ["HARNESS_ULTRAREVIEW"] = "not-a-word"  # and from the environment too
                try:
                    self.assertEqual(self.load(), want)
                finally:
                    del os.environ["HARNESS_ULTRAREVIEW"]

    def test_wave_review_off_words_mean_unset(self):
        for value in ("off", "0", "false", "no"):
            with self.subTest(value=value):
                self.write_settings({"HARNESS_WAVE_REVIEW": value})
                got = self.load()
                self.assertIsNone(got["wave_tier"])
                self.assertIsNone(got["wave_effort"])
                self.assertEqual(got["problems"], [])

    def test_json_numbers_in_the_file_read_as_their_text(self):
        self.write_settings({"HARNESS_WAVE_REVIEW": 0})
        got = self.load()
        self.assertIsNone(got["wave_tier"])
        self.assertEqual(got["problems"], [])
        self.write_settings({"HARNESS_CODE_TIER": 7})
        self.assertEqual(self.load()["problems"], ["HARNESS_CODE_TIER='7' is not one of sonnet, opus, fable; ignored"])

    def test_environment_wins_when_not_blank(self):
        self.write_settings(OKINAWA_ENV)
        os.environ["HARNESS_CODE_TIER"] = "sonnet"
        got = self.load()
        self.assertEqual(got["code_tier"], "sonnet")
        # the other keys still come from the file
        self.assertEqual(got["code_effort"], "xhigh")
        self.assertEqual(got["review_tier"], "opus")
        self.assertEqual(got["wave_tier"], "fable")

        # a blank environment value falls through to the file
        for blank in ("", "   ", "\t"):
            with self.subTest(blank=repr(blank)):
                os.environ["HARNESS_CODE_TIER"] = blank
                self.assertEqual(self.load()["code_tier"], "opus")

    def test_environment_alone_without_a_settings_file(self):
        os.environ.update(
            HARNESS_CODE_TIER="fable",
            HARNESS_CODE_EFFORT="low",
            HARNESS_REVIEW_TIER="sonnet",
            HARNESS_ULTRAREVIEW="no",
            HARNESS_WAVE_REVIEW="opus",
        )
        self.assertEqual(
            self.load(),
            {
                "code_tier": "fable",
                "code_effort": "low",
                "review_tier": "sonnet",
                "wave_tier": "opus",
                "wave_effort": "xhigh",
                "problems": [],
            },
        )

    def test_environment_overrides_every_key_over_the_file(self):
        self.write_settings(OKINAWA_ENV)
        os.environ.update(
            HARNESS_CODE_TIER="fable",
            HARNESS_CODE_EFFORT="low",
            HARNESS_REVIEW_TIER="sonnet",
            HARNESS_ULTRAREVIEW="on",
            HARNESS_WAVE_REVIEW="off",
        )
        got = self.load()
        self.assertEqual(got["code_tier"], "fable")
        self.assertEqual(got["code_effort"], "low")
        self.assertEqual(got["review_tier"], "sonnet")
        self.assertIsNone(got["wave_tier"])
        self.assertIsNone(got["wave_effort"])
        self.assertNotIn("ultrareview", got)
        self.assertEqual(got["problems"], [])

    def test_settings_local_json_is_never_read(self):
        # alone: nothing is read
        self.write_settings(OKINAWA_ENV, name="settings.local.json")
        self.assertEqual(self.load(), DEFAULTS)
        # beside settings.json: it does not override, even key by key
        self.write_settings({"HARNESS_CODE_TIER": "opus"})
        self.write_settings(
            {"HARNESS_CODE_TIER": "fable", "HARNESS_REVIEW_TIER": "sonnet", "HARNESS_ULTRAREVIEW": "off"},
            name="settings.local.json",
        )
        want = dict(DEFAULTS)
        want["code_tier"] = "opus"
        self.assertEqual(self.load(), want)
        # an invalid value there adds no problem
        self.write_settings({"HARNESS_CODE_TIER": "gpt", "HARNESS_WAVE_REVIEW": "yes"}, name="settings.local.json")
        self.assertEqual(self.load()["problems"], [])

    def test_a_broken_settings_file_gives_the_defaults(self):
        (self.main / ".claude").mkdir()
        (self.main / ".claude" / "settings.json").write_text("{not json", encoding="utf-8")
        self.assertEqual(self.load(), DEFAULTS)

    def test_case_and_whitespace_are_ignored(self):
        # from the file
        self.write_settings(
            {
                "HARNESS_CODE_TIER": " Opus ",
                "HARNESS_CODE_EFFORT": "XHIGH",
                "HARNESS_REVIEW_TIER": "\tFABLE\n",
                "HARNESS_ULTRAREVIEW": "OFF",
                "HARNESS_WAVE_REVIEW": " Sonnet ",
            }
        )
        self.assertEqual(
            self.load(),
            {
                "code_tier": "opus",
                "code_effort": "xhigh",
                "review_tier": "fable",
                "wave_tier": "sonnet",
                "wave_effort": "xhigh",
                "problems": [],
            },
        )
        # and from the environment
        os.environ.update(
            HARNESS_CODE_TIER=" SONNET",
            HARNESS_CODE_EFFORT=" Max ",
            HARNESS_REVIEW_TIER="Opus",
            HARNESS_ULTRAREVIEW=" YES ",
            HARNESS_WAVE_REVIEW="OFF",
        )
        self.assertEqual(
            self.load(),
            {
                "code_tier": "sonnet",
                "code_effort": "max",
                "review_tier": "opus",
                "wave_tier": None,
                "wave_effort": None,
                "problems": [],
            },
        )

    def test_invalid_values_fail_toward_todays_behaviour(self):
        cases = [
            ("HARNESS_CODE_TIER", "gpt", "code_tier", None),
            ("HARNESS_CODE_EFFORT", "extreme", "code_effort", None),
            ("HARNESS_REVIEW_TIER", "haiku", "review_tier", None),
            ("HARNESS_WAVE_REVIEW", "yes", "wave_tier", None),
        ]
        for key, value, field, today in cases:
            with self.subTest(key=key, value=value, source="file"):
                self.write_settings({key: value})
                got = self.load()
                self.assertEqual(got[field], today)
                self.assertEqual(got["wave_effort"], None)
                self.assertEqual(len(got["problems"]), 1, got["problems"])
                line = got["problems"][0]
                self.assertIsInstance(line, str)
                self.assertIn(key, line)
                self.assertIn(repr(value), line)
                self.assertNotIn("\n", line)
                # nothing else changed
                rest = {k: v for k, v in got.items() if k not in (field, "problems")}
                rest_default = {k: v for k, v in DEFAULTS.items() if k not in (field, "problems")}
                self.assertEqual(rest, rest_default)
            with self.subTest(key=key, value=value, source="environment"):
                self.write_settings({})
                os.environ[key] = value
                try:
                    got = self.load()
                finally:
                    del os.environ[key]
                self.assertEqual(got[field], today)
                self.assertEqual(len(got["problems"]), 1, got["problems"])
                self.assertIn(key, got["problems"][0])
                self.assertIn(repr(value), got["problems"][0])

    def test_problem_line_wording_names_the_allowed_values(self):
        self.write_settings({"HARNESS_CODE_TIER": "gpt"})
        self.assertEqual(
            self.load()["problems"],
            ["HARNESS_CODE_TIER='gpt' is not one of sonnet, opus, fable; ignored"],
        )
        self.write_settings({"HARNESS_CODE_EFFORT": "extreme"})
        self.assertEqual(
            self.load()["problems"],
            ["HARNESS_CODE_EFFORT='extreme' is not one of low, medium, high, xhigh, max; ignored"],
        )
        self.write_settings({"HARNESS_REVIEW_TIER": "haiku"})
        self.assertEqual(
            self.load()["problems"],
            ["HARNESS_REVIEW_TIER='haiku' is not one of sonnet, opus, fable; ignored"],
        )
        self.write_settings({"HARNESS_ULTRAREVIEW": "maybe"})  # #443: no setting, so no problem either
        self.assertEqual(self.load()["problems"], [])
        self.write_settings({"HARNESS_WAVE_REVIEW": "yes"})
        self.assertEqual(
            self.load()["problems"],
            ["HARNESS_WAVE_REVIEW='yes' is not one of sonnet, opus, fable, off, 0, false, no; ignored"],
        )

    def test_the_problem_shows_the_value_stripped(self):
        self.write_settings({"HARNESS_CODE_TIER": "  GPT-5  "})
        (line,) = self.load()["problems"]
        self.assertIn("HARNESS_CODE_TIER", line)
        # stripped; whether the case is kept is the implementation's choice
        self.assertIn("'gpt-5'", line.lower())
        self.assertNotIn("  ", line)

    def test_several_invalid_values_give_one_problem_each_and_valid_keys_still_apply(self):
        self.write_settings(
            {
                "HARNESS_CODE_TIER": "gpt",
                "HARNESS_CODE_EFFORT": "extreme",
                "HARNESS_REVIEW_TIER": "opus",
                "HARNESS_ULTRAREVIEW": "maybe",
                "HARNESS_WAVE_REVIEW": "yes",
            }
        )
        got = self.load()
        self.assertEqual(
            {k: v for k, v in got.items() if k != "problems"},
            {
                "code_tier": None,
                "code_effort": None,
                "review_tier": "opus",
                "wave_tier": None,
                "wave_effort": None,
            },
        )
        self.assertEqual(len(got["problems"]), 3)
        for key in ("HARNESS_CODE_TIER", "HARNESS_CODE_EFFORT", "HARNESS_WAVE_REVIEW"):
            self.assertEqual(sum(key in line for line in got["problems"]), 1, key)
        for key in ("HARNESS_REVIEW_TIER", "HARNESS_ULTRAREVIEW"):
            self.assertFalse(any(key in line for line in got["problems"]), key)

    # Malformed settings files: settings_env skips a file it cannot read, parse or use, and
    # setting() takes only a string or number (never a bool, null or list) from the file.
    def write_raw(self, text, name="settings.json"):
        (self.main / ".claude").mkdir(exist_ok=True)
        (self.main / ".claude" / name).write_text(text, encoding="utf-8")

    def test_malformed_settings_files_give_the_defaults_and_no_problems(self):
        good = dict(OKINAWA_ENV)
        cases = {
            "env missing": json.dumps({"other": good}),
            "env a list": json.dumps({"env": [good]}),
            "env a string": json.dumps({"env": "HARNESS_CODE_TIER=opus"}),
            "env null": json.dumps({"env": None}),
            "top level a list": json.dumps([{"env": good}]),
            "top level a string": json.dumps("env"),
            "top level null": "null",
            "empty file": "",
            "truncated json": '{"env": {"HARNESS_CODE_TIER": "opus"',
            "keys nested one level down": json.dumps({"env": {"env": good}}),
            "keys at the top level": json.dumps(good),
        }
        for label, text in cases.items():
            with self.subTest(label):
                self.write_raw(text)
                self.assertEqual(self.load(), DEFAULTS)

    def test_settings_json_that_is_a_directory_gives_the_defaults(self):
        (self.main / ".claude" / "settings.json").mkdir(parents=True)
        self.assertEqual(self.load(), DEFAULTS)

    def test_a_dot_claude_that_is_a_file_gives_the_defaults(self):
        (self.main / ".claude").write_text("x", encoding="utf-8")
        self.assertEqual(self.load(), DEFAULTS)

    def test_null_list_object_and_bool_values_in_the_file_count_as_unset(self):
        for value in (None, ["opus"], {"tier": "opus"}, True, False):
            for key in SETTINGS:
                with self.subTest(key=key, value=value):
                    self.write_settings({key: value})
                    self.assertEqual(self.load(), DEFAULTS)

    def test_one_bad_key_does_not_hide_the_good_ones(self):
        self.write_settings({"HARNESS_CODE_TIER": None, "HARNESS_CODE_EFFORT": ["low"], "HARNESS_REVIEW_TIER": "fable"})
        self.assertEqual(self.load(), dict(DEFAULTS, review_tier="fable"))

    def test_a_broken_local_file_beside_a_good_settings_json_is_moot(self):
        self.write_settings({"HARNESS_CODE_TIER": "opus"})
        self.write_raw("{broken", name="settings.local.json")
        self.assertEqual(self.load(), dict(DEFAULTS, code_tier="opus"))

    def test_the_environment_is_read_at_call_time(self):
        self.write_settings({"HARNESS_CODE_TIER": "opus"})
        self.assertEqual(self.load()["code_tier"], "opus")
        os.environ["HARNESS_CODE_TIER"] = "sonnet"
        self.assertEqual(self.load()["code_tier"], "sonnet")
        os.environ["HARNESS_CODE_TIER"] = "fable"
        self.assertEqual(self.load()["code_tier"], "fable")
        os.environ["HARNESS_CODE_TIER"] = "gpt"  # invalid: ignored, not the earlier or the file value
        got = self.load()
        self.assertIsNone(got["code_tier"])
        self.assertEqual(len(got["problems"]), 1)
        del os.environ["HARNESS_CODE_TIER"]
        got = self.load()
        self.assertEqual(got["code_tier"], "opus")
        self.assertEqual(got["problems"], [])

    def test_the_settings_file_is_read_at_call_time(self):
        self.write_settings({"HARNESS_REVIEW_TIER": "opus"})
        self.assertEqual(self.load()["review_tier"], "opus")
        self.write_settings({"HARNESS_REVIEW_TIER": "fable", "HARNESS_ULTRAREVIEW": "off"})
        got = self.load()
        self.assertEqual(got, dict(DEFAULTS, review_tier="fable"))
        (self.main / ".claude" / "settings.json").unlink()
        self.assertEqual(self.load(), DEFAULTS)

    def test_main_as_a_relative_path_or_with_a_trailing_slash(self):
        self.write_settings(OKINAWA_ENV)
        self.assertEqual(self.routing.load_routing(str(self.main) + "/"), OKINAWA)
        self.assertEqual(self.routing.load_routing(str(self.main) + "//"), OKINAWA)
        cwd = os.getcwd()
        self.addCleanup(os.chdir, cwd)
        other = Path(tempfile.mkdtemp(prefix="harness-routing-other-", dir=str(self.main.parent))).resolve()
        self.addCleanup(shutil.rmtree, str(other), True)
        os.chdir(str(self.main.parent))
        self.assertEqual(self.routing.load_routing(self.main.name), OKINAWA)
        self.assertEqual(self.routing.load_routing(self.main.name + "/"), OKINAWA)
        self.assertEqual(self.routing.load_routing("./" + self.main.name), OKINAWA)
        # a relative path names its own directory, not the one an earlier call used
        self.assertEqual(self.routing.load_routing(other.name), DEFAULTS)
        os.chdir(str(self.main))
        self.assertEqual(self.routing.load_routing("."), OKINAWA)
        self.assertEqual(self.routing.load_routing("./"), OKINAWA)

    def test_a_missing_main_gives_the_defaults(self):
        self.assertEqual(self.routing.load_routing(str(self.main / "nope")), DEFAULTS)

    def test_load_routing_does_not_mutate_the_environment_or_settings(self):
        self.write_settings(OKINAWA_ENV)
        path = self.main / ".claude" / "settings.json"
        before_file = path.read_bytes()
        before_env = dict(os.environ)
        self.load()
        self.assertEqual(path.read_bytes(), before_file)
        self.assertEqual(dict(os.environ), before_env)


class Routes(RoutingCase):
    def test_default_routes_match_the_ticket_examples(self):
        d = dict(DEFAULTS)
        self.assertEqual(
            self.routing.code_route("task", "L", "high", d),
            {"tier": "opus", "effort": "xhigh", "from": "labels", "labels_tier": "opus"},
        )
        self.assertEqual(
            self.routing.review_route("high", d),
            {"tier": "opus", "effort": "xhigh", "from": "labels", "labels_tier": "opus"},
        )
        self.assertEqual(
            self.routing.review_route("low", d),
            {"tier": "opus", "effort": "high", "from": "labels", "labels_tier": "opus"},
        )

    def test_okinawa_routes_match_the_ticket_examples(self):
        self.write_settings(OKINAWA_ENV)
        r = self.load()
        self.assertEqual(
            self.routing.code_route("task", "L", "high", r),
            {"tier": "opus", "effort": "xhigh", "from": "HARNESS_CODE_TIER", "labels_tier": "opus"},
        )
        # HARNESS_REVIEW_TIER replaces the labels' review rule, their xhigh included
        self.assertEqual(
            self.routing.review_route("high", r),
            {"tier": "opus", "effort": "high", "from": "HARNESS_REVIEW_TIER", "labels_tier": "opus"},
        )

    def test_code_route_with_and_without_the_override(self):
        # without: the rubric, over a spread of labels, from labels; xhigh for size:L or risk:high only
        table = [
            ("task", "S", "low", "sonnet", "high"),
            ("bug", "S", "low", "opus", "high"),
            ("task", "M", "low", "opus", "high"),
            ("task", None, None, "opus", "high"),
            ("task", "L", "low", "opus", "xhigh"),
            ("chore", "S", "high", "opus", "xhigh"),
            ("bug", "M", "high", "opus", "xhigh"),
            ("refactor", "L", None, "opus", "xhigh"),
        ]
        for kind, size, risk, want, effort in table:
            with self.subTest(kind=kind, size=size, risk=risk, override=False):
                self.assertEqual(
                    self.routing.code_route(kind, size, risk, dict(DEFAULTS)),
                    {"tier": want, "effort": effort, "from": "labels", "labels_tier": want},
                )
        # with a tier override: it replaces the labels' tier and their effort, whatever the labels say
        for override in TIERS:
            for kind, size, risk, labels, _ in table:
                with self.subTest(kind=kind, size=size, risk=risk, override=override):
                    routing = dict(DEFAULTS, code_tier=override)
                    self.assertEqual(
                        self.routing.code_route(kind, size, risk, routing),
                        {"tier": override, "effort": "high", "from": "HARNESS_CODE_TIER", "labels_tier": labels},
                    )

    def test_code_route_effort_is_independent_of_the_tier_override(self):
        for effort in EFFORTS:
            with self.subTest(effort=effort, tier=None):
                routing = dict(DEFAULTS, code_effort=effort)
                self.assertEqual(
                    self.routing.code_route("task", "S", "low", routing),
                    {"tier": "sonnet", "effort": effort, "from": "labels", "labels_tier": "sonnet"},
                )
            # #239: HARNESS_CODE_EFFORT wins over the labels' xhigh too
            for size, risk in (("L", "low"), ("M", "high"), ("L", "high")):
                with self.subTest(effort=effort, tier=None, size=size, risk=risk):
                    routing = dict(DEFAULTS, code_effort=effort)
                    self.assertEqual(
                        self.routing.code_route("task", size, risk, routing),
                        {"tier": "opus", "effort": effort, "from": "labels", "labels_tier": "opus"},
                    )
            with self.subTest(effort=effort, tier="fable"):
                routing = dict(DEFAULTS, code_tier="fable", code_effort=effort)
                self.assertEqual(
                    self.routing.code_route("task", "S", "low", routing),
                    {"tier": "fable", "effort": effort, "from": "HARNESS_CODE_TIER", "labels_tier": "sonnet"},
                )

    def test_code_route_ignores_the_review_and_wave_settings(self):
        routing = dict(DEFAULTS, review_tier="sonnet", wave_tier="fable", wave_effort="xhigh")
        self.assertEqual(
            self.routing.code_route("task", "M", "low", routing),
            {"tier": "opus", "effort": "high", "from": "labels", "labels_tier": "opus"},
        )

    def test_review_route_effort_is_xhigh_on_risk_high_by_the_labels_or_on_fable(self):
        # without an override: always opus; risk:high carries xhigh (#239: no longer fable)
        for risk, tier, effort in (("high", "opus", "xhigh"), ("low", "opus", "high"), (None, "opus", "high"),
                                   ("medium", "opus", "high")):
            with self.subTest(risk=risk, override=None):
                self.assertEqual(
                    self.routing.review_route(risk, dict(DEFAULTS)),
                    {"tier": tier, "effort": effort, "from": "labels", "labels_tier": tier},
                )
        # with an override: effort follows the resulting tier (xhigh on fable only), from names the setting
        for risk, labels in (("high", "opus"), ("low", "opus")):
            for override in TIERS:
                with self.subTest(risk=risk, override=override):
                    routing = dict(DEFAULTS, review_tier=override)
                    self.assertEqual(
                        self.routing.review_route(risk, routing),
                        {
                            "tier": override,
                            "effort": "xhigh" if override == "fable" else "high",
                            "from": "HARNESS_REVIEW_TIER",
                            "labels_tier": labels,
                        },
                    )

    def test_review_route_reads_review_settings_only(self):
        routing = dict(DEFAULTS, code_tier="sonnet", code_effort="max", wave_tier="opus", wave_effort="xhigh")
        self.assertEqual(
            self.routing.review_route("high", routing),
            {"tier": "opus", "effort": "xhigh", "from": "labels", "labels_tier": "opus"},
        )
        self.assertEqual(
            self.routing.review_route("low", routing),
            {"tier": "opus", "effort": "high", "from": "labels", "labels_tier": "opus"},
        )

    def test_routes_from_load_routing_end_to_end(self):
        self.write_settings({"HARNESS_CODE_EFFORT": "max", "HARNESS_REVIEW_TIER": "fable"})
        r = self.load()
        self.assertEqual(
            self.routing.code_route("bug", "S", "low", r),
            {"tier": "opus", "effort": "max", "from": "labels", "labels_tier": "opus"},
        )
        self.assertEqual(
            self.routing.review_route("low", r),
            {"tier": "fable", "effort": "xhigh", "from": "HARNESS_REVIEW_TIER", "labels_tier": "opus"},
        )

    def test_routes_do_not_mutate_the_routing(self):
        routing = dict(DEFAULTS, code_tier="opus", review_tier="fable")
        before = dict(routing)
        self.routing.code_route("task", "L", "high", routing)
        self.routing.review_route("high", routing)
        self.assertEqual(routing, before)


class NoAutomaticFable(RoutingCase):
    """Ticket #239: no route picks Fable on its own. size:L and risk:high give Opus at effort xhigh for the
    coding stages; risk:high gives an Opus review at xhigh; S+low non-bug is still sonnet; everything else opus with
    effort high (#848). Fable comes only from a setting that names it (HARNESS_CODE_TIER / HARNESS_REVIEW_TIER = fable)."""

    KINDS = ("task", "bug", "chore", "refactor", "docs", "")
    SIZES = ("S", "M", "L", None)
    RISKS = ("low", "medium", "high", None)

    def test_code_route_by_the_labels_for_every_combination(self):
        efforts = set()
        for kind, size, risk in itertools.product(self.KINDS, self.SIZES, self.RISKS):
            with self.subTest(kind=kind, size=size, risk=risk):
                tier = expected_label_tier(kind, size, risk)
                effort = expected_label_effort(kind, size, risk)
                got = self.routing.code_route(kind, size, risk, dict(DEFAULTS))
                self.assertEqual(got, {"tier": tier, "effort": effort, "from": "labels", "labels_tier": tier})
                self.assertNotEqual(got["tier"], "fable")
                efforts.add(effort)
        self.assertEqual(efforts, {"high", "xhigh"})  # both outcomes exercised

    def test_review_route_by_the_labels_for_every_risk(self):
        for risk in self.RISKS + ("",):
            with self.subTest(risk=risk):
                self.assertEqual(
                    self.routing.review_route(risk, dict(DEFAULTS)),
                    {"tier": "opus", "effort": expected_review_effort(risk), "from": "labels", "labels_tier": "opus"},
                )

    def test_the_labels_xhigh_is_exactly_size_l_or_risk_high(self):
        # Each dimension on its own flips the effort: size L with a quiet risk, risk high with a quiet size.
        cases = [
            (("task", "M", "low"), "high"),
            (("task", "L", "low"), "xhigh"),
            (("task", "M", "high"), "xhigh"),
            (("task", "S", "low"), "high"),
            (("task", "S", "high"), "xhigh"),
            (("bug", "S", "low"), "high"),
            (("bug", "L", None), "xhigh"),
            (("chore", None, "high"), "xhigh"),
            (("chore", None, None), "high"),
        ]
        for (kind, size, risk), effort in cases:
            with self.subTest(kind=kind, size=size, risk=risk):
                self.assertEqual(self.routing.code_route(kind, size, risk, dict(DEFAULTS))["effort"], effort)

    def test_explicit_fable_still_routes_to_fable(self):
        for kind, size, risk in itertools.product(("task", "bug"), ("S", "M", "L"), ("low", "high")):
            with self.subTest(stage="code", kind=kind, size=size, risk=risk):
                got = self.routing.code_route(kind, size, risk, dict(DEFAULTS, code_tier="fable"))
                self.assertEqual((got["tier"], got["from"]), ("fable", "HARNESS_CODE_TIER"))
                self.assertEqual(got["labels_tier"], expected_label_tier(kind, size, risk))
        for risk in ("low", "high", None):
            with self.subTest(stage="review", risk=risk):
                self.assertEqual(
                    self.routing.review_route(risk, dict(DEFAULTS, review_tier="fable")),
                    {"tier": "fable", "effort": "xhigh", "from": "HARNESS_REVIEW_TIER", "labels_tier": "opus"},
                )

    def test_explicit_fable_from_the_settings_file_end_to_end(self):
        self.write_settings({"HARNESS_CODE_TIER": "Fable", "HARNESS_REVIEW_TIER": " FABLE "})
        r = self.load()
        self.assertEqual(self.routing.code_route("task", "L", "high", r)["tier"], "fable")
        self.assertEqual(self.routing.review_route("high", r),
                         {"tier": "fable", "effort": "xhigh", "from": "HARNESS_REVIEW_TIER", "labels_tier": "opus"})
        # without the settings, the same labels never give fable
        self.write_settings({})
        r = self.load()
        self.assertEqual(self.routing.code_route("task", "L", "high", r)["tier"], "opus")
        self.assertEqual(self.routing.review_route("high", r)["tier"], "opus")


class Module(RoutingCase):
    def test_constants(self):
        self.assertEqual(self.routing.TIERS, TIERS)
        self.assertEqual(self.routing.EFFORTS, EFFORTS)
        self.assertEqual(self.routing.WAVE_EFFORT, "xhigh")

    def test_imports_only_the_standard_library_and_harness_lib(self):
        self.assertTrue(ROUTING_PY.is_file(), "plugins/harness/lib/harness_lib/routing.py does not exist")
        tree = ast.parse(ROUTING_PY.read_text(encoding="utf-8"))
        stdlib_dir = Path(sysconfig.get_paths()["stdlib"]).resolve()
        found = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                found.extend((alias.name.split(".")[0], 0) for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                found.append(((node.module or "").split(".")[0], node.level))
        self.assertIn(("__future__", 0), found)  # from __future__ import annotations
        for top, level in found:
            if level:  # a relative import inside harness_lib
                continue
            with self.subTest(module=top):
                if top in ("__future__", "harness_lib") or top in sys.builtin_module_names:
                    continue
                spec = importlib.util.find_spec(top)
                origin = getattr(spec, "origin", None)
                self.assertIsNotNone(origin, f"{top} cannot be located")
                self.assertTrue(
                    Path(origin).resolve().is_relative_to(stdlib_dir)
                    if hasattr(Path, "is_relative_to")
                    else str(Path(origin).resolve()).startswith(str(stdlib_dir)),
                    f"{top} is not in the standard library ({origin})",
                )
                self.assertNotIn("site-packages", str(origin))

    def test_design_md_lists_the_routing_settings(self):
        text = (PLUGIN.parent.parent / "docs" / "design.md").read_text(encoding="utf-8")
        design = re.sub(r"<!--.*?-->", "", text, flags=re.DOTALL)  # a comment documents nothing
        lines = design.splitlines()
        # the words each setting's "values" cell must list (from the ticket's allowed values)
        words = {
            "HARNESS_CODE_TIER": TIERS,
            "HARNESS_CODE_EFFORT": EFFORTS,
            "HARNESS_REVIEW_TIER": TIERS,
            "HARNESS_WAVE_REVIEW": TIERS + ("off",),
        }
        for key in SETTINGS:
            with self.subTest(setting=key):
                rows = [ln for ln in lines if ln.lstrip().startswith("| `%s` |" % key)]
                self.assertEqual(len(rows), 1, "want one Settings-table row for %s, found %d" % (key, len(rows)))
                cells = [c.strip() for c in rows[0].strip().strip("|").split("|")]
                self.assertEqual(len(cells), 3, rows[0])  # setting | values | default
                self.assertEqual(cells[0], "`%s`" % key)
                self.assertTrue(cells[1], "empty allowed-values cell for %s" % key)
                self.assertTrue(cells[2], "empty default cell for %s" % key)
                for word in words[key]:
                    self.assertRegex(cells[1], r"(?<![A-Za-z0-9])%s(?![A-Za-z0-9])" % re.escape(word))
        # routing.py as its own entry under "### harness_lib modules" (ticket #250), the Layout
        # block's lib/ line and the harness_lib intro paragraph still there once each
        lib_lines = [ln for ln in lines if ln.strip().startswith("lib/") and "harness_lib/" in ln]
        self.assertEqual(len(lib_lines), 1, "want one lib/ line in the Layout block")
        paragraphs = [ln for ln in lines if ln.startswith("Code shared between files lives in")]
        self.assertEqual(len(paragraphs), 1)
        heads = [i for i, ln in enumerate(lines) if ln.rstrip() == "### harness_lib modules"]
        self.assertEqual(len(heads), 1, "want one '### harness_lib modules' heading")
        end = next((i for i in range(heads[0] + 1, len(lines)) if re.match(r"#{1,6} ", lines[i])), len(lines))
        entries = [ln for ln in lines[heads[0] + 1:end] if ln.startswith("- `routing.py`: ")]
        self.assertEqual(len(entries), 1, "want one `routing.py` entry under '### harness_lib modules'")
        for term in ("`load_routing(main)`", "`code_route(kind, size, risk, routing)`",
                     "`review_route(risk, routing)`", "`label_tier(kind, size, risk)`"):
            self.assertIn(term, entries[0])

    def test_future_annotations_is_enabled(self):
        text = ROUTING_PY.read_text(encoding="utf-8")
        self.assertIn("from __future__ import annotations", text)


class CodexRoutes(RoutingCase):
    def test_code_review_and_planner_routes_table(self):
        sol, astra = "gpt-6.2-sol", "gpt-6.3-astra"
        for size, risk, code, review in (("S", "low", "high", "high"), ("L", "low", "xhigh", "high"),
                                          ("M", "high", "xhigh", "xhigh"), (None, None, "high", "high")):
            for result, model, effort in (
                (self.routing.codex_code_route("bug", size, risk), sol, code),
                (self.routing.codex_review_route(risk), astra, review),
                (self.routing.codex_planner_route(), astra, "xhigh"),
            ):
                self.assertEqual(result, {"tier": model, "effort": effort, "from": "labels", "labels_tier": model})

    def test_codex_next_route(self):
        for model in ("gpt-6.2-sol", "gpt-6.3-astra"):
            self.assertEqual(self.routing.codex_next_route(model, "high"), (model, "xhigh"))
            for effort in ("xhigh", "max"):
                self.assertIsNone(self.routing.codex_next_route(model, effort))


class DefaultEffort(RoutingCase):
    """#848: a Claude route always names its effort: high unless a label rule or a setting says otherwise."""

    STAGES = ("tests", "breaker", "code", "review")

    def test_every_claude_route_names_an_effort(self):
        kinds, sizes, risks = ("task", "bug", "refactor"), ("S", "M", "L", None), ("low", "medium", "high", None)
        settings = [{}] + [{key: tier} for key in ("code_tier", "review_tier") for tier in TIERS]
        for setting in settings:
            with self.subTest(setting=setting):
                routing = dict(DEFAULTS, **setting)
                for stage, kind, size, risk, attempt in itertools.product(self.STAGES, kinds, sizes, risks, (1, 2, 3)):
                    got = self.routing.stage_route(stage, kind, size, risk, routing, driver="claude", attempt=attempt)
                    where = (stage, kind, size, risk, attempt, got)
                    self.assertIn(got["tier"], TIERS, where)
                    self.assertIn(got["effort"], ("high", "xhigh"), where)
                    if risk == "low" and size != "L" and attempt < 3 and got["tier"] != "fable":
                        self.assertEqual(got["effort"], "high", where)
                for cached in TIERS:  # a cache with a tier and no labels
                    want = "xhigh" if cached == "fable" and "code_tier" not in setting else "high"
                    self.assertEqual(self.routing.cached_code_route(cached, routing)["effort"], want, cached)
        with self.subTest("the ladder from sonnet"):  # opus at high, opus at xhigh, then park
            for effort in (None,) + tuple(EFFORTS):
                self.assertEqual(self.routing.next_route("sonnet", effort), ("opus", "high"), effort)
            self.assertEqual(self.routing.next_route("opus", "high"), ("opus", "xhigh"))
            self.assertIsNone(self.routing.next_route("opus", "xhigh"))
        with self.subTest("a Gemini route still names none"):
            got = self.routing.stage_route("code", "task", "S", "low", DEFAULTS, driver="gemini")
            self.assertIsNone(got["effort"])

    def test_the_effort_setting_and_the_xhigh_rules_still_win(self):
        for effort in EFFORTS:
            for tier in (None,) + tuple(TIERS):
                routing = dict(DEFAULTS, code_effort=effort, code_tier=tier)
                for stage, size, risk in itertools.product(("tests", "breaker", "code"), ("S", "L"), ("low", "high")):
                    with self.subTest(effort=effort, tier=tier, stage=stage, size=size, risk=risk):
                        got = self.routing.stage_route(stage, "task", size, risk, routing)
                        self.assertEqual(got["effort"], effort)
                self.assertEqual(self.routing.cached_code_route("opus", routing)["effort"], effort)
            with self.subTest(effort=effort, stage="review"):  # the setting is the coding stages' alone
                got = self.routing.stage_route("review", "task", "S", "low", dict(DEFAULTS, code_effort=effort))
                self.assertEqual(got["effort"], "high")
        for stage, size, risk, want in (("code", "L", "low", "xhigh"), ("code", "S", "high", "xhigh"),
                                        ("tests", "L", "low", "xhigh"), ("breaker", "M", "high", "xhigh"),
                                        ("review", "S", "high", "xhigh"), ("review", "L", "low", "high")):
            with self.subTest(stage=stage, size=size, risk=risk):
                self.assertEqual(self.routing.stage_route(stage, "task", size, risk, DEFAULTS)["effort"], want)
        for effort in (None, "low", "medium", "high"):  # None: a record written before #848
            self.assertEqual(self.routing.next_route("opus", effort), ("opus", "xhigh"), effort)
        for tier, effort in (("opus", "xhigh"), ("opus", "max"), ("fable", "high"), ("fable", "xhigh")):
            self.assertIsNone(self.routing.next_route(tier, effort), (tier, effort))


class AsymmetricStageRoute(RoutingCase):
    def test_claude_asymmetric_stage_routing_and_escalations(self):
        """#783: Attempt-1 tests/code on size:S and size:M risk:low (tasks, bugs, refactors) use sonnet;
        review, breaker, size:L, risk:high, and Attempt-2+ escalations use opus."""
        for stage in ("tests", "code"):
            for kind in ("task", "bug", "chore", "refactor"):
                for size in ("S", "M"):
                    with self.subTest(stage=stage, kind=kind, size=size):
                        r1 = self.routing.stage_route(stage, kind, size, "low", DEFAULTS, driver="claude", attempt=1)
                        self.assertEqual((r1["tier"], r1["effort"]), ("sonnet", "high"))
                        r2 = self.routing.stage_route(stage, kind, size, "low", DEFAULTS, driver="claude", attempt=2)
                        self.assertEqual((r2["tier"], r2["effort"]), ("opus", "high"))
                        r3 = self.routing.stage_route(stage, kind, size, "low", DEFAULTS, driver="claude", attempt=3)
                        self.assertEqual((r3["tier"], r3["effort"]), ("opus", "xhigh"))
            # size:L and risk:high stay on opus xhigh even on Attempt 1.
            self.assertEqual(
                self.routing.stage_route(stage, "task", "L", "low", DEFAULTS, driver="claude", attempt=1)["tier"],
                "opus",
            )
            self.assertEqual(
                self.routing.stage_route(stage, "task", "L", "low", DEFAULTS, driver="claude", attempt=1)["effort"],
                "xhigh",
            )
            self.assertEqual(
                self.routing.stage_route(stage, "task", "S", "high", DEFAULTS, driver="claude", attempt=1)["tier"],
                "opus",
            )
            self.assertEqual(
                self.routing.stage_route(stage, "task", "S", "high", DEFAULTS, driver="claude", attempt=1)["effort"],
                "xhigh",
            )
        # breaker and review stay on Frontier (opus) even for size:S risk:low Attempt 1.
        self.assertEqual(
            self.routing.stage_route("breaker", "task", "S", "low", DEFAULTS, driver="claude", attempt=1)["tier"],
            "opus",
        )
        self.assertEqual(
            self.routing.stage_route("review", "task", "S", "low", DEFAULTS, driver="claude", attempt=1)["tier"],
            "opus",
        )
        self.assertEqual(
            self.routing.stage_route("review", "task", "S", "high", DEFAULTS, driver="claude", attempt=1)["effort"],
            "xhigh",
        )
        # Explicit project override still wins.
        pinned = dict(DEFAULTS, code_tier="opus")
        self.assertEqual(
            self.routing.stage_route("code", "task", "M", "low", pinned, driver="claude", attempt=1)["tier"],
            "opus",
        )

    def test_codex_and_gemini_asymmetric_stage_routing(self):
        # Codex: Mid-Tier gpt-6.2-sol on S/M low Attempt 1; Frontier gpt-6.3-astra on Attempt 2+, breaker, review, L/high.
        self.assertEqual(
            self.routing.stage_route("code", "bug", "M", "low", driver="codex", attempt=1)["tier"],
            "gpt-6.2-sol",
        )
        self.assertEqual(
            self.routing.stage_route("code", "bug", "M", "low", driver="codex", attempt=2)["tier"],
            "gpt-6.3-astra",
        )
        self.assertEqual(
            self.routing.stage_route("review", "task", "S", "low", driver="codex", attempt=1)["tier"],
            "gpt-6.3-astra",
        )
        self.assertEqual(
            self.routing.stage_route("breaker", "task", "S", "low", driver="codex", attempt=1)["tier"],
            "gpt-6.3-astra",
        )

        # Gemini: Mid-Tier neon-high (or neon-medium on S non-bug) on Attempt 1; Frontier carbon-high on Attempt 2+/review/L/high.
        self.assertEqual(
            self.routing.stage_route("tests", "bug", "M", "low", driver="gemini", attempt=1)["tier"],
            "gemini-4-neon-high",
        )
        self.assertEqual(
            self.routing.stage_route("tests", "bug", "M", "low", driver="gemini", attempt=2)["tier"],
            "gemini-4-carbon-high",
        )
        self.assertEqual(
            self.routing.stage_route("review", "task", "S", "low", driver="gemini", attempt=1)["tier"],
            "gemini-4-carbon-high",
        )
        self.assertEqual(
            self.routing.stage_route("code", "task", "L", "low", driver="gemini", attempt=1)["tier"],
            "gemini-4-carbon-high",
        )


if __name__ == "__main__":
    unittest.main()
