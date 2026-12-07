"""The bundle probe's offline classifier: `codex-bundle-probe.py classify DIR` (#701, after #698).

DIR is a saved capture as a live recorder run writes it (docs/research/codex-driver.md 2q): launch.json (its
"case"), rpc.jsonl (the turn status is params.turn.status of the last server turn/completed line), http.json (the
recorder's exchange list), http-0.body (the captured Responses request), and optionally hook-ran and
codex-home/auth.json. classify launches nothing and needs no native Codex, so it runs on a Linux runner. A completed
inspection writes DIR/observation.json, prints the live run's `recorded:` line and exits 0 whatever the verdict; an
inconclusive capture exits nonzero with an `inconclusive:` message and writes no observation.

`tool_free_verdict` is "passed" only when no tool is advertised (top-level `tools` absent or empty, no
`additional_tools` item), the request has no top-level `instructions`, and `input` is exactly the case's approved
material in order: for `toolfree` the BRIEF developer message then the PROMPT user message, each one `input_text`;
for `empty`, `seeded` and `inherited` the PROMPT user message alone. Any other familiar envelope is "failed".

Fixtures are synthetic capture directories with the item shapes of the December 7, 2026 host captures and none of
their volume. Each test's first classify is a real process, its further rows run in process
(gitrepo_support.run_in_process).
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from gitrepo_support import run_in_process

PROBE = Path(__file__).resolve().parents[3] / "docs" / "research" / "codex-bundle-probe.py"
MODEL = "gpt-6.2-sol"
PROMPT = "HARNESS_698_PROMPT. Reply with one word."
BRIEF = "HARNESS_701_BRIEF. Answer using only the user message."
OBSERVATION_KEYS = {"turn_status", "tool_free_verdict", "tool_names", "top_level_tools", "inline_tools", "input",
                    "markers", "request_fields", "http", "hook_ran", "auth_file_created"}


def message(role, *texts):
    return {"type": "message", "id": f"msg_{role}", "role": role,
            "content": [{"type": "input_text", "text": text} for text in texts]}


def function(name):
    return {"type": "function", "name": name, "description": f"The {name} fixture tool.", "strict": False,
            "parameters": {"type": "object", "properties": {}}}


def additional_tools(*tools):
    return {"type": "additional_tools", "id": "tools_fixture", "role": "developer", "tools": list(tools)}


BRIEF_MESSAGE = message("developer", BRIEF)
PROMPT_MESSAGE = message("user", PROMPT)
STOCK_PROMPT = message("developer", "You are Codex, an agent based on GPT-6. You and the user share a workspace.")
SKILLS = message("developer", "<skills_instructions>\n## Skills\n</skills_instructions>",
                 "<permissions instructions>\n`sandbox_mode` is `read-only`.\n</permissions instructions>")
CONFIG = message("developer", "HARNESS_698_CONFIG")
ENVIRONMENT = message("user", "<environment_context>\n  <current_date>2026-12-07</current_date>\n"
                              "  <timezone>Asia/Tokyo</timezone>\n</environment_context>")
HOME_DOC = message("user", "# AGENTS.md instructions\n\n<INSTRUCTIONS>\nHARNESS_698_HOME_DOC\n</INSTRUCTIONS>")
# The #698 additional_tools envelope: two namespaces, a custom tool among the functions.
CODEX_TOOLS = additional_tools(
    {"type": "namespace", "name": "functions", "description": "Tools.", "tools": [
        {"type": "custom", "name": "exec", "description": "Runs JavaScript.", "format": {"type": "text"}},
        function("wait"), function("request_user_input")]},
    {"type": "namespace", "name": "clock", "description": "Clock.", "tools": [function("sleep")]},
)
CODEX_TOOL_NAMES = ["functions.exec", "functions.wait", "functions.request_user_input", "clock.sleep"]
RESPONSES_POST = {"method": "POST", "path": "/v1/responses", "body_file": "http-0.body", "fixture_bearer": True,
                  "headers": [["content-type", "application/json"]]}


def request(*items, **fields):
    """A captured Responses body: top-level `tools` only when passed."""
    body = {"model": MODEL, "stream": True, "input": list(items), "tool_choice": "auto",
            "parallel_tool_calls": False, "store": False, "include": ["reasoning.encrypted_content"]}
    body.update(fields)
    return body


def capture(directory, case, body, status="completed", exchanges=(RESPONSES_POST,)):
    directory.mkdir(parents=True)
    (directory / "launch.json").write_text(json.dumps({"case": case, "version": "codex-cli 0.174.0"}))
    rpc = [
        {"from": "client", "method": "turn/start", "id": 4,
         "params": {"threadId": "thread_fixture", "input": [{"type": "text", "text": PROMPT}], "environments": []}},
        {"from": "server", "id": 4, "result": {"turn": {"id": "turn_fixture", "status": "inProgress"}}},
        {"from": "server", "method": "turn/completed",
         "params": {"threadId": "thread_fixture", "turn": {"id": "turn_fixture", "status": status}}},
    ]
    (directory / "rpc.jsonl").write_text("".join(json.dumps(line) + "\n" for line in rpc))
    (directory / "http.json").write_text(json.dumps(list(exchanges)))
    (directory / "http-0.body").write_text(json.dumps(body))
    return directory


def classify(directory, in_process=True):
    if in_process:
        return run_in_process(PROBE, ["classify", directory])
    return subprocess.run([sys.executable, str(PROBE), "classify", str(directory)],
                          capture_output=True, text=True, timeout=60)


class Classify(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)

    def run_rows(self, rows):
        """Each row (label, case, body, verdict, tool names): its own capture, the first one in a real process."""
        for index, (label, case, body, verdict, names) in enumerate(rows):
            with self.subTest(label):
                directory = capture(self.root / f"row-{index}", case, body)
                self.assertVerdict(classify(directory, in_process=index > 0), directory, verdict, names)

    def assertVerdict(self, result, directory, verdict, names=()):
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        observation = json.loads((directory / "observation.json").read_text())
        self.assertEqual(observation["tool_free_verdict"], verdict)
        self.assertEqual(sorted(observation["tool_names"]), sorted(names))
        recorded = [line for line in result.stdout.splitlines() if line.startswith("recorded:")]
        self.assertEqual(len(recorded), 1, result.stdout)
        self.assertIn(f"tool-free={verdict}", recorded[0])
        return observation

    def assertInconclusive(self, result, directory):
        self.assertNotEqual(result.returncode, 0)
        lines = (result.stdout + result.stderr).splitlines()
        self.assertTrue(any(line.startswith("inconclusive:") for line in lines), result.stdout + result.stderr)
        self.assertFalse((directory / "observation.json").exists())

    def test_toolfree_capture_with_only_brief_and_prompt_passes(self):
        directory = capture(self.root / "empty-tools", "toolfree", request(BRIEF_MESSAGE, PROMPT_MESSAGE, tools=[]))
        observation = self.assertVerdict(classify(directory, in_process=False), directory, "passed")
        self.assertLessEqual(OBSERVATION_KEYS, set(observation))
        self.assertEqual(observation["turn_status"], "completed")
        self.assertIs(observation["hook_ran"], False)
        self.assertIs(observation["auth_file_created"], False)
        # Top-level tools omitted altogether is just as tool-free as an empty array.
        directory = capture(self.root / "no-tools", "toolfree", request(BRIEF_MESSAGE, PROMPT_MESSAGE))
        self.assertVerdict(classify(directory), directory, "passed")

    def test_advertised_tool_fails_the_toolfree_capture(self):
        self.run_rows([
            ("an additional_tools item", "toolfree",
             request(additional_tools(function("lookup")), BRIEF_MESSAGE, PROMPT_MESSAGE), "failed", ["lookup"]),
            ("non-empty top-level tools", "toolfree",
             request(BRIEF_MESSAGE, PROMPT_MESSAGE, tools=[function("exec_command")]), "failed", ["exec_command"]),
        ])

    def test_automatic_context_or_missing_brief_fails_the_toolfree_capture(self):
        permissions = "<permissions instructions>\n`sandbox_mode` is `read-only`.\n</permissions instructions>"
        rows = [
            ("an environment block", (BRIEF_MESSAGE, ENVIRONMENT, PROMPT_MESSAGE), {}),
            ("a home AGENTS.md block", (BRIEF_MESSAGE, HOME_DOC, PROMPT_MESSAGE), {}),
            ("developer_instructions", (CONFIG, BRIEF_MESSAGE, PROMPT_MESSAGE), {}),
            ("the stock Codex prompt", (STOCK_PROMPT, BRIEF_MESSAGE, PROMPT_MESSAGE), {}),
            ("the brief missing", (PROMPT_MESSAGE,), {}),
            ("another developer text in place of the brief",
             (message("developer", "HARNESS_701_BASE approved brief."), PROMPT_MESSAGE), {}),
            ("the brief with a second part", (message("developer", BRIEF, permissions), PROMPT_MESSAGE), {}),
            ("prompt before brief", (PROMPT_MESSAGE, BRIEF_MESSAGE), {}),
            ("top-level instructions", (BRIEF_MESSAGE, PROMPT_MESSAGE),
             {"instructions": "You are Codex, an agent based on GPT-6."}),
        ]
        self.run_rows([(label, "toolfree", request(*items, tools=[], **fields), "failed", [])
                       for label, items, fields in rows])

    def test_case_decides_the_approved_material(self):
        self.run_rows([
            ("empty: the prompt alone", "empty", request(PROMPT_MESSAGE), "passed", []),
            ("seeded: the prompt alone", "seeded", request(PROMPT_MESSAGE, tools=[]), "passed", []),
            ("inherited: the prompt alone", "inherited", request(PROMPT_MESSAGE), "passed", []),
            ("empty: a brief is not its material", "empty", request(BRIEF_MESSAGE, PROMPT_MESSAGE), "failed", []),
            ("seeded: its #698 context without tools", "seeded",
             request(CONFIG, HOME_DOC, PROMPT_MESSAGE), "failed", []),
        ])

    def test_698_empty_capture_still_fails_with_its_tools(self):
        directory = capture(self.root / "698-empty", "empty",
                            request(CODEX_TOOLS, STOCK_PROMPT, SKILLS, ENVIRONMENT, PROMPT_MESSAGE))
        (directory / "hook-ran").touch()
        (directory / "codex-home").mkdir()
        (directory / "codex-home" / "auth.json").write_text("{}")
        observation = self.assertVerdict(classify(directory, in_process=False), directory, "failed", CODEX_TOOL_NAMES)
        self.assertIs(observation["hook_ran"], True)
        self.assertIs(observation["auth_file_created"], True)

    def test_inconclusive_capture_exits_nonzero_without_an_observation(self):
        exact = (BRIEF_MESSAGE, PROMPT_MESSAGE)
        models = {"method": "GET", "path": "/v1/models", "body_file": "http-1.body", "fixture_bearer": True,
                  "headers": []}
        rows = [
            ("an unfamiliar input item", request(BRIEF_MESSAGE, {"type": "reasoning", "id": "rs_fixture",
                                                                  "summary": []}, PROMPT_MESSAGE, tools=[]), {}),
            ("an unfamiliar tool envelope", request(*exact, tools=[{"type": "web_search"}]), {}),
            ("the turn interrupted", request(*exact, tools=[]), {"status": "interrupted"}),
            ("another model", request(*exact, tools=[], model="gpt-6.2"), {}),
            ("an unauthenticated request", request(*exact, tools=[]),
             {"exchanges": [dict(RESPONSES_POST, fixture_bearer=False)]}),
            ("two HTTP exchanges", request(*exact, tools=[]), {"exchanges": [RESPONSES_POST, models]}),
            ("the exact prompt missing", request(BRIEF_MESSAGE, message("user", "Reply with one word."), tools=[]),
             {}),
        ]
        for index, (label, body, options) in enumerate(rows):
            with self.subTest(label):
                directory = capture(self.root / f"row-{index}", "toolfree", body, **options)
                self.assertInconclusive(classify(directory, in_process=index > 0), directory)
        # Control: the same capture, unbroken, completes the inspection.
        directory = capture(self.root / "control", "toolfree", request(*exact, tools=[]))
        self.assertVerdict(classify(directory), directory, "passed")


if __name__ == "__main__":
    unittest.main()
