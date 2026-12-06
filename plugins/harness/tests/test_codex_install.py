"""`harness-codex install` writes the Codex skills, AGENTS.md block and terminal rules, `harness-codex status`
names what is stale, and `scripts/install.sh --codex` runs the Codex install after the Claude steps (#571, #618).

Each test copies the plugin's bin, hooks, lib, skills and codex folders into a temporary checkout beside a small
user/CLAUDE.md fixture, so the sources the tool renders can change under it. HOME, CODEX_HOME and PATH are
temporary; `codex` is a fake that only answers --version. Each test's first run is a real process, its further
rows run in process (gitrepo_support.run_in_process).

The interface this module pins (#571's rulings):
- the instructions source is <checkout>/user/CLAUDE.md, the checkout being the plugin folder's grandparent;
- install takes --codex-home (else CODEX_HOME, else ~/.codex) and --skills-dir (else ~/.agents/skills); AGENTS.md
  is <codex home>/AGENTS.md and each skill <skills dir>/harness-<name>/ with SKILL.md and .harness-generated;
- terminal rules come from <checkout>/.codex/rules/harness.rules and go to <codex home>/rules/harness.rules;
- `status --json` prints {"current": bool, "items": [{"name", "ok", "detail"}, ...]}, one item per thing it
  checks: "hooks", "agents" (the AGENTS.md block), "rules", "canary" and "skill:<name>" for each supported skill;
- `install.sh --codex` runs <checkout>/plugins/harness/bin/harness-codex install.
"""
from __future__ import annotations

import ast
import hashlib
from itertools import product
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True  # loading the lib and the tool must not leave __pycache__ in the checkout

from gitrepo_support import run_in_process  # noqa: E402

PLUGIN = Path(__file__).resolve().parents[1]
REPO = PLUGIN.parents[1]
sys.path.insert(0, str(PLUGIN / "lib"))
from harness_lib.driver_materials import SUPPORTED_SKILLS, render_skill  # noqa: E402

PIN = "0.174.0"
BEGIN, END = "<!-- harness:begin -->", "<!-- harness:end -->"
RULES_PATH = Path("rules/harness.rules")
RULES_BEGIN, RULES_END = b"# BEGIN Harness terminal rules", b"# END Harness terminal rules"
FORBIDDEN_PREFIXES = {
    ("git", "push", "--force"), ("git", "push", "-f"), ("git", "push", "--force-with-lease"),
    ("gh", "repo", "delete"), ("gh", "release", "delete"),
    ("gh", "secret", "set"), ("gh", "secret", "delete"),
    ("security", "add-generic-password"), ("security", "delete-generic-password"),
}
HARNESS_COMMANDS = (
    ("harness-board", "ready"), ("harness-pr", "checks", "632"), ("harness-work", "runs"),
    ("harness-red", "--help"), ("harness-gpt", "--help"),
)
CODEX_DIAGNOSTICS = (("harness-codex", "probe"), ("harness-codex", "check"), ("harness-codex", "check", "--json"))
BARE_COMMANDS = (("git", "status"), ("gh", "pr", "view"), *HARNESS_COMMANDS)
LIMIT = 32 * 1024   # Codex's project-doc limit (project_doc_max_bytes), in bytes
INSTRUCTIONS = ("# How I work\n\n"
                "- Fixture rule alpha-571: answer in one paragraph.\n"
                "- Fixture rule bravo-571: name the evidence.\n")
BINDING_TOKEN = "foxtrot-571"   # appended to the copied codex/bindings/common.md

FAKE_CODEX = """#!/usr/bin/env python3
import sys
if sys.argv[1:] == ["--version"]:
    print("codex-cli 0.174.0")
    sys.exit(0)
sys.exit(1)
"""

FAKE_CLAUDE = """import json, os, sys
with open(os.environ["CLAUDE_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps(sys.argv[1:]) + "\\n")
print("9.9.9 (Claude Code, fake)" if sys.argv[1:] == ["--version"] else "ok")
"""

FAKE_LAUNCHCTL = """import json, os, sys
with open(os.environ["LAUNCHCTL_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps(sys.argv[1:]) + "\\n")
"""

# The fake harness-codex the installer runs: it records its arguments and what the Claude steps had done by then.
FAKE_TOOL = """import json, os, sys
home = os.environ["HOME"]
log = os.environ["CLAUDE_LOG"]
calls = sum(1 for line in open(log, encoding="utf-8") if line.strip()) if os.path.exists(log) else 0
with open(os.environ["CODEX_TOOL_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"argv": sys.argv[1:], "claude_calls": calls,
                         "claude_md": os.path.exists(os.path.join(home, ".claude", "CLAUDE.md")),
                         "settings": os.path.exists(os.path.join(home, ".claude", "settings.json"))}) + "\\n")
print("fake harness-codex ran golf-571")
"""


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def executable(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def nonblank(text):
    return [line.rstrip() for line in text.splitlines() if line.strip()]


def without_block(text):
    """The text with its harness block (BEGIN through END) cut out, or as it is without one."""
    if BEGIN not in text:
        return text
    return text[:text.index(BEGIN)] + text[text.index(END) + len(END):]


def rule_prefixes(block, decision):
    """Expand literal alternatives in the installed policy without evaluating the rule file."""
    for statement in ast.parse(block).body:
        if not isinstance(statement, ast.Expr) or not isinstance(statement.value, ast.Call):
            continue
        call = statement.value
        if not isinstance(call.func, ast.Name) or call.func.id != "prefix_rule":
            continue
        arguments = {keyword.arg: keyword.value for keyword in call.keywords}
        if ast.literal_eval(arguments["decision"]) == decision:
            pattern = ast.literal_eval(arguments["pattern"])
            yield from product(*(word if isinstance(word, list) else [word] for word in pattern))


def filler(size, tag):
    """Owner text of exactly `size` ASCII bytes, in 64-byte lines ending with a newline."""
    lines = [f"{tag} {i:05d} ".ljust(63, "x") + "\n" for i in range(size // 64)]
    rest = size % 64
    if rest:
        lines.append("y" * (rest - 1) + "\n")
    text = "".join(lines)
    assert len(text.encode()) == size
    return text


def restore_imports(folders):
    """A cleanup that leaves sys.modules as it is now: run_in_process imports harness_lib from the temporary copy,
    which is gone once the test ends, and a later module in the same process must import the checkout's own."""
    saved = {name: module for name, module in sys.modules.items()
             if name == "harness_lib" or name.startswith("harness_lib.")}
    prefixes = tuple(os.path.join(folder, "") for folder in folders)

    def restore():
        for name, module in list(sys.modules.items()):
            path = getattr(module, "__file__", None)
            if (name == "harness_lib" or name.startswith("harness_lib.")
                    or (isinstance(path, str) and os.path.abspath(path).startswith(prefixes))):
                del sys.modules[name]
        sys.modules.update(saved)

    return restore


class CodexInstall(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.addCleanup(restore_imports({temporary.name, str(self.root)}))
        self.checkout = self.root / "checkout with spaces"
        self.plugin = self.checkout / "plugins/harness"
        for folder in ("bin", "hooks", "lib", "skills", "codex"):
            shutil.copytree(PLUGIN / folder, self.plugin / folder, ignore=shutil.ignore_patterns("__pycache__"))
        with (self.plugin / "codex/bindings/common.md").open("a", encoding="utf-8") as fh:
            fh.write(f"\nFixture binding {BINDING_TOKEN}.\n")
        self.tool = self.plugin / "bin/harness-codex"
        self.adapter = self.plugin / "hooks/codex_pretool.py"
        self.instructions = self.checkout / "user/CLAUDE.md"
        self.instructions.parent.mkdir(parents=True)
        self.instructions.write_text(INSTRUCTIONS, encoding="utf-8")
        self.rules_source = self.checkout / ".codex" / RULES_PATH
        self.rules_source.parent.mkdir(parents=True)
        shutil.copyfile(REPO / ".codex" / RULES_PATH, self.rules_source)
        self.home = self.root / "home"
        self.codex_home = self.home / ".codex"
        self.codex_home.mkdir(parents=True)
        self.hooks = self.codex_home / "hooks.json"
        self.agents_md = self.codex_home / "AGENTS.md"
        self.skills = self.home / ".agents/skills"
        self.stamp = self.home / ".claude/harness/codex/canary.json"
        self.bin = self.root / "path"
        self.bin.mkdir()
        for name in ("git", "python3", "sh", "bash"):
            (self.bin / name).symlink_to(shutil.which(name))
        self.fake = executable(self.bin / "codex", FAKE_CODEX)
        self.env = dict(PATH=str(self.bin), HOME=str(self.home), CODEX_HOME=str(self.codex_home),
                        HARNESS_CODEX=str(self.fake), HARNESS_GPT="off", GIT_CONFIG_NOSYSTEM="1",
                        PYTHONDONTWRITEBYTECODE="1")
        self._ran_a_process = False

    def run_tool(self, *args):
        if self._ran_a_process:
            return run_in_process(self.tool, args, cwd=self.root, env=self.env)
        self._ran_a_process = True
        return subprocess.run([sys.executable, str(self.tool), *args], cwd=self.root, env=self.env,
                              text=True, capture_output=True, timeout=60)

    def install(self, *args):
        result = self.run_tool("install", *args)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def assert_skill(self, folder, name):
        target = folder / f"harness-{name}"
        self.assertTrue((target / "SKILL.md").is_file(), target)
        self.assertEqual((target / "SKILL.md").read_text(encoding="utf-8"), render_skill(self.plugin, name), name)
        digest = sha256(self.plugin / "skills" / name / "SKILL.md")[:12]
        self.assertIn(digest, (target / ".harness-generated").read_text(encoding="utf-8"), name)

    def assert_block(self, path, original, tokens, gone=()):
        """AGENTS.md holds one harness block with each token, the common binding and none of `gone`, and outside it
        the owner's lines of `original` (None: no file before), in their order."""
        self.assertTrue(path.is_file(), path)
        text = path.read_text(encoding="utf-8")
        self.assertEqual((text.count(BEGIN), text.count(END)), (1, 1), text)
        start, stop = text.index(BEGIN), text.index(END)
        self.assertLess(start, stop)
        block = text[start:stop]
        for token in (*tokens, BINDING_TOKEN):
            self.assertIn(token, block)
        for token in gone:
            self.assertNotIn(token, text)
        self.assertEqual(nonblank(text[:start] + text[stop + len(END):]), nonblank(without_block(original or "")))
        return text

    def test_install_writes_supported_skills_with_marker(self):
        self.assertTrue({"work", "plan", "land", "standup"} <= set(SUPPORTED_SKILLS))
        self.assertTrue((self.plugin / "skills/cloud/SKILL.md").is_file())
        self.assertNotIn("cloud", SUPPORTED_SKILLS)   # a plugin skill Codex does not run: never installed
        with (self.plugin / "skills/standup/SKILL.md").open("a", encoding="utf-8") as fh:
            fh.write("\nFixture line delta-571.\n")
        wanted = {f"harness-{name}" for name in SUPPORTED_SKILLS}
        explicit = self.root / "custom skills"
        for case, args, folder in (("--skills-dir", ("--skills-dir", str(explicit)), explicit),
                                   ("default", (), self.skills)):
            with self.subTest(case=case):
                self.install(*args)
                self.assertTrue(folder.is_dir(), folder)
                self.assertEqual({path.name for path in folder.iterdir()}, wanted)
                for name in SUPPORTED_SKILLS:
                    self.assert_skill(folder, name)
                self.assertIn("delta-571", (folder / "harness-standup/SKILL.md").read_text(encoding="utf-8"))
                if case == "--skills-dir":
                    self.assertFalse(self.skills.exists())

    def test_install_keeps_foreign_and_prunes_own_stale(self):
        def skill(name, text, marker=None):
            folder = self.skills / name
            folder.mkdir(parents=True)
            (folder / "SKILL.md").write_text(text, encoding="utf-8")
            if marker is not None:
                (folder / ".harness-generated").write_text(marker, encoding="utf-8")
            return folder

        skill("harness-retired-571", "---\nname: retired-571\n---\n# Retired\n", "0123456789ab\n")
        skill("harness-cloud", "---\nname: cloud\n---\n# Cloud\n", "0123456789ab\n")
        skill("harness-plan", "---\nname: plan\n---\n# An older render\n", "000000000000\n")
        foreign = [skill("harness-mine", "---\nname: mine\n---\n# The owner's own\n"),
                   skill("notes-571", "---\nname: notes-571\n---\n# Another tool's skill\n")]

        def snapshot():
            return {str(path): path.read_bytes() for folder in foreign for path in folder.rglob("*") if path.is_file()}

        before = snapshot()
        self.install()
        self.assertEqual({path.name for path in self.skills.iterdir()},
                         {f"harness-{name}" for name in SUPPORTED_SKILLS} | {"harness-mine", "notes-571"})
        for name in SUPPORTED_SKILLS:
            self.assert_skill(self.skills, name)
        self.assertEqual(snapshot(), before)

        # A folder without the marker is never touched, even under a supported skill's name.
        shutil.rmtree(self.skills / "harness-work")
        foreign.append(skill("harness-work", "---\nname: work\n---\n# The owner's own work skill\n"))
        before = snapshot()
        self.run_tool("install")
        self.assertEqual(snapshot(), before)
        self.assertFalse((self.skills / "harness-work/.harness-generated").exists())

    def test_agents_block_replaced_and_rest_kept(self):
        originals = {
            "absent": None,
            "owner file": "# Owner notes\n\nAlways answer in English.\n",
            "earlier block": f"# Owner notes\n{BEGIN}\nstale block charlie-571\n{END}\nOwner footer line.\n",
        }
        homes = {}
        for case, original in originals.items():
            with self.subTest(case=case, install="first"):
                home = homes[case] = self.root / f"codex home {case}"
                home.mkdir()
                if original is not None:
                    (home / "AGENTS.md").write_text(original, encoding="utf-8")
                self.install("--codex-home", str(home))
                self.assert_block(home / "AGENTS.md", original, ("alpha-571", "bravo-571"),
                                  gone=("charlie-571",))
        self.instructions.write_text(INSTRUCTIONS.replace("alpha-571", "echo-571"), encoding="utf-8")
        for case, original in originals.items():
            with self.subTest(case=case, install="after a source change"):
                path = homes[case] / "AGENTS.md"
                self.install("--codex-home", str(homes[case]))
                text = self.assert_block(path, original, ("echo-571", "bravo-571"), gone=("alpha-571", "charlie-571"))
                self.install("--codex-home", str(homes[case]))
                self.assertEqual(path.read_text(encoding="utf-8"), text)   # a current block is left as it is

    def test_agents_block_size_limit(self):
        measure = self.root / "codex home measure"
        measure.mkdir()
        self.install("--codex-home", str(measure))
        self.assertTrue((measure / "AGENTS.md").is_file())
        written = (measure / "AGENTS.md").read_bytes()
        block = len(written[written.index(BEGIN.encode()):written.index(END.encode()) + len(END)])
        old = f"{BEGIN}\n{filler(LIMIT // 2 - 64, 'earlier block')}{END}\n"
        cases = (
            ("fits under the limit", filler(LIMIT - block - 64, "owner"), True),
            ("past the limit", filler(LIMIT - block + 64, "owner"), False),
            # The limit counts the file after the earlier block is replaced, not before.
            ("replaces a large earlier block", filler(LIMIT - 32 - len(old.encode()), "owner") + old, True),
        )
        for case, original, fits in cases:
            with self.subTest(case=case):
                self.assertLessEqual(len(original.encode()), LIMIT + 64)
                home = self.root / f"codex home {case}"
                home.mkdir()
                path = home / "AGENTS.md"
                path.write_text(original, encoding="utf-8")
                result = self.run_tool("install", "--codex-home", str(home))
                if fits:
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assert_block(path, original, ("alpha-571",), gone=("earlier block",))
                    self.assertLessEqual(len(path.read_bytes()), LIMIT)
                else:
                    self.assertNotEqual(result.returncode, 0, result.stdout)
                    self.assertEqual(path.read_text(encoding="utf-8"), original)
                    self.assertEqual(len(nonblank(result.stderr)), 1, result.stderr)

    def rules_parts(self, path):
        self.assertTrue(path.is_file(), f"Missing installed rules: {path}")
        data = path.read_bytes()
        self.assertEqual((data.count(RULES_BEGIN), data.count(RULES_END)), (1, 1), data)
        before, _, block = data.partition(RULES_BEGIN)
        block, end, after = block.partition(RULES_END)
        self.assertTrue(end, data)
        return before, block, after

    def assert_policy(self, path, *, allowed, unapproved=()):
        policy = path.read_bytes()
        rules = {decision: tuple(rule_prefixes(policy, decision)) for decision in ("forbidden", "prompt", "allow")}
        for wanted, commands in (("allow", allowed), ("forbidden", sorted(FORBIDDEN_PREFIXES)),
                                 (None, unapproved)):
            for argv in commands:
                with self.subTest(argv=argv, decision=wanted):
                    decision = next((decision for decision, prefixes in rules.items()
                                     if any(argv[:len(prefix)] == prefix for prefix in prefixes)), None)
                    if wanted is None:
                        self.assertNotEqual(decision, "allow")
                    else:
                        self.assertEqual(decision, wanted)

    def test_install_rules_follow_selected_checkout(self):
        other_checkout = self.root / "other checkout with spaces"
        shutil.copytree(self.checkout, other_checkout)
        login_bin = self.root / "login checkout/plugins/harness/bin"
        target_bin = self.root / "plugins/harness/bin"
        for bin_dir in (login_bin, target_bin):
            executable(bin_dir / "harness-board", "#!/bin/sh\nexit 99\n")
        self.env["PATH"] = os.pathsep.join((str(login_bin), self.env["PATH"]))
        path = self.codex_home / RULES_PATH
        path.parent.mkdir()
        owner_before = b'prefix_rule(pattern=["owner-check"], decision="allow")\n'
        owner_after = b'\n# Owner footer\n'
        path.write_bytes(owner_before + self.rules_source.read_bytes().rstrip(b"\n") + owner_after)
        harness_commands = (*HARNESS_COMMANDS, *CODEX_DIAGNOSTICS)

        previous_bin = None
        for checkout in (self.checkout, other_checkout):
            with self.subTest(checkout=checkout.name):
                selected_bin = checkout / "plugins/harness/bin"
                self.tool = selected_bin / "harness-codex"
                self.install()
                before, block, after = self.rules_parts(path)
                self.assertEqual((before, after), (owner_before, owner_after))
                absolute = tuple((str(selected_bin / command), *args) for command, *args in harness_commands)
                wrong_bins = (login_bin, target_bin) if previous_bin is None else (login_bin, target_bin, previous_bin)
                unapproved = [(str(bin_dir / command), *args) for bin_dir in wrong_bins
                              for command, *args in harness_commands]
                for tool in ("harness-codex", str(self.tool)):
                    unapproved.extend(((tool,), (tool, "install"), (tool, "canary"), (tool, "unknown"),
                                       (tool, "--dangerously-bypass-hook-trust", "check")))
                check = (str(self.tool), "check")
                assignment = f"PATH={selected_bin}"
                unapproved.extend((("env", *check), ("env", assignment, *check), ("export", assignment),
                                   (assignment, *check), ("sh", "-c", "harness-codex check"),
                                   ("bash", "-lc", "harness-codex check"),
                                   ("codex", "--dangerously-bypass-approvals-and-sandbox")))
                self.assert_policy(path, allowed=(*BARE_COMMANDS, *CODEX_DIAGNOSTICS, *absolute, ("owner-check",)),
                                   unapproved=unapproved)
                if previous_bin is not None:
                    self.assertNotIn(os.fsencode(previous_bin), block)
                previous_bin = selected_bin

    def test_install_reports_hook_trust_when_registration_changes(self):
        with self.subTest(registration="created"):
            created = self.install()
            self.assertIn("/hooks", created.stderr)
            self.assertRegex(created.stderr.lower(), r"\b(?:trust|approve)\b")

        current = self.hooks.read_text(encoding="utf-8")
        self.hooks.write_text(current.replace(str(self.checkout), str(self.root / "older checkout")), encoding="utf-8")
        with self.subTest(registration="updated"):
            updated = self.install()
            self.assertEqual(self.hooks.read_text(encoding="utf-8"), current)
            self.assertIn("/hooks", updated.stderr)
            self.assertRegex(updated.stderr.lower(), r"\b(?:trust|approve)\b")

        with self.subTest(registration="unchanged"):
            unchanged = self.install()
            self.assertIn("hooks: unchanged", unchanged.stdout)
            self.assertNotIn("/hooks", unchanged.stderr)

    def test_install_rules_in_selected_codex_home(self):
        explicit_home, env_home = self.root / "explicit home", self.root / "environment home"
        self.env["CODEX_HOME"] = str(env_home)
        cases = (
            ("flag overrides environment", explicit_home, ("--codex-home", str(explicit_home)),
             (env_home, self.codex_home)),
            ("CODEX_HOME", env_home, (), (self.codex_home,)),
            ("default", self.codex_home, (), ()),
        )
        for case, home, args, untouched in cases:
            with self.subTest(case=case):
                if home == self.codex_home:
                    del self.env["CODEX_HOME"]
                self.install(*args)
                _, block, _ = self.rules_parts(home / RULES_PATH)
                self.assertEqual(FORBIDDEN_PREFIXES - set(rule_prefixes(block, "forbidden")), set())
                for other in untouched:
                    self.assertFalse((other / RULES_PATH).exists(), other)

    def test_install_rules_preserves_owner_bytes(self):
        path = self.codex_home / RULES_PATH
        path.parent.mkdir()
        prefix = '# Café  \r\n\r\nprefix_rule(pattern=["owner-check"], decision="allow")\n'.encode()
        suffix = b'\n\r\nprefix_rule(pattern=["owner-footer"], decision="prompt")  '
        retired = b'prefix_rule(pattern=["retired-harness-check"], decision="allow")'
        earlier_block = RULES_BEGIN + b"\n" + retired + b"\n" + RULES_END
        for case, original in (("owner only", prefix), ("old block", prefix + earlier_block + suffix)):
            with self.subTest(case=case):
                path.write_bytes(original)
                self.install()
                before, block, after = self.rules_parts(path)
                if case == "old block":
                    self.assertEqual((before, after), (prefix, suffix))
                    self.assertNotIn(retired, block)
                else:
                    self.assertTrue(before.startswith(prefix) or after.endswith(prefix), (before, after))
                installed = path.read_bytes()
                self.install()
                self.assertEqual(path.read_bytes(), installed)

    def write_stamp(self):
        self.stamp.parent.mkdir(parents=True, exist_ok=True)
        self.stamp.write_text(json.dumps({"codex_version": PIN, "adapter_sha256": sha256(self.adapter), "ok": True,
                                          "at": "2026-12-04T00:00:00Z", "detail": "fixture"}))

    def status(self):
        result = self.run_tool("status", "--json")
        self.assertIn(result.returncode, (0, 1), result.stdout + result.stderr)
        self.assertTrue(result.stdout.strip(), result.stderr)
        body = json.loads(result.stdout)
        names = [item["name"] for item in body["items"]]
        self.assertEqual(len(names), len(set(names)), names)
        self.assertEqual(set(names), {"hooks", "agents", "rules", "canary"} | {f"skill:{name}" for name in SUPPORTED_SKILLS})
        stale = {item["name"] for item in body["items"] if item["ok"] is not True}
        self.assertIs(body["current"], not stale)
        self.assertEqual(result.returncode, 0 if not stale else 1, result.stdout + result.stderr)
        return stale

    def test_status_reports_stale_items(self):
        self.install()
        self.write_stamp()
        self.assertEqual(self.status(), set())
        aside = self.root / "aside"
        aside.mkdir()

        def append(path, text):
            saved = path.read_bytes()
            with path.open("a", encoding="utf-8") as fh:
                fh.write(text)
            return lambda: path.write_bytes(saved)

        def move(path):
            target = aside / path.name
            path.rename(target)
            return lambda: target.rename(path)

        def rewrite(path, text):
            saved = path.read_bytes()
            path.write_text(text, encoding="utf-8")
            return lambda: path.write_bytes(saved)

        changes = {
            "skill:plan": lambda: append(self.plugin / "skills/plan/SKILL.md", "\nFixture line hotel-571.\n"),
            "skill:standup": lambda: move(self.skills / "harness-standup"),
            "agents": lambda: append(self.instructions, "- Fixture rule india-571.\n"),
            "canary": lambda: append(self.adapter, "\n# fixture change juliet-571\n"),
            "hooks": lambda: rewrite(self.hooks, '{"hooks": {}}'),
        }
        rows = [(f"{name} changed", {name}, [change]) for name, change in changes.items()]
        rows.append(("AGENTS.md removed", {"agents"}, [lambda: move(self.agents_md)]))
        rows.append(("all at once", set(changes), list(changes.values())))
        for case, expected, apply in rows:
            with self.subTest(case=case):
                undo = [change() for change in apply]
                try:
                    self.assertEqual(self.status(), expected)
                finally:
                    for step in reversed(undo):
                        step()
        self.assertEqual(self.status(), set())

        new_rule = b'prefix_rule(pattern=["new-fixture-check", "inspect"], decision="allow")\n'
        source = self.rules_source.read_bytes()
        self.rules_source.write_bytes(source.replace(RULES_END, new_rule + RULES_END, 1))
        self.assertEqual(self.status(), {"rules"})
        self.install()
        self.assertEqual(self.status(), set())
        _, block, _ = self.rules_parts(self.codex_home / RULES_PATH)
        self.assertIn(("new-fixture-check", "inspect"), set(rule_prefixes(block, "allow")))

    def test_install_sh_codex_flag(self):
        tree = self.root / "installer"
        shutil.copytree(REPO / "scripts", tree / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(REPO / "user", tree / "user")
        for name in (".claude-plugin", ".codex"):
            (tree / name).symlink_to(REPO / name)
        plugin = tree / "plugins/harness"
        (plugin / "bin").mkdir(parents=True)
        for entry in PLUGIN.iterdir():
            if entry.name != "bin":
                (plugin / entry.name).symlink_to(entry)
        for entry in (PLUGIN / "bin").iterdir():
            if entry.name != "harness-codex":
                (plugin / "bin" / entry.name).symlink_to(entry)
        executable(plugin / "bin/harness-codex", f"#!{sys.executable}\n{FAKE_TOOL}")
        fakebin = self.root / "fakebin"
        for name, source in (("claude", FAKE_CLAUDE), ("launchctl", FAKE_LAUNCHCTL)):
            script = self.root / f"{name}.py"
            script.write_text(source, encoding="utf-8")
            executable(fakebin / name, f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n')
        home, state = self.root / "installer home", self.root / "installer state"
        logs = {name: state / f"{name}.log" for name in ("claude", "launchctl", "codex")}

        def records(path):
            return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []

        def installer(*args):
            for folder in (home, state):   # the same paths for each run, so the outputs compare line for line
                shutil.rmtree(folder, ignore_errors=True)
                folder.mkdir()
            env = {k: v for k, v in os.environ.items() if not k.startswith(("HARNESS_", "CLAUDE_", "LAUNCHCTL_", "CODEX"))}
            env.update(HOME=str(home), PATH=os.pathsep.join([str(fakebin), "/usr/bin", "/bin"]),
                       CLAUDE_BIN=str(fakebin / "claude"), CLAUDE_LOG=str(logs["claude"]),
                       HARNESS_LAUNCHCTL=str(fakebin / "launchctl"), LAUNCHCTL_LOG=str(logs["launchctl"]),
                       CODEX_TOOL_LOG=str(logs["codex"]))
            result = subprocess.run(["sh", str(tree / "scripts/install.sh"), *args], cwd=self.root, env=env,
                                    capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            settings = home / ".claude/settings.json"
            self.assert_policy(home / ".codex" / RULES_PATH, allowed=BARE_COMMANDS)
            return {"stdout": result.stdout.splitlines(), "claude": records(logs["claude"]),
                    "codex": records(logs["codex"]),
                    "claude_md": (home / ".claude/CLAUDE.md").read_bytes(),
                    "settings": json.loads(settings.read_text(encoding="utf-8")) if settings.exists() else None}

        plain = installer()
        flagged = installer("--codex")
        self.assertEqual(plain["codex"], [])
        self.assertEqual(len(flagged["codex"]), 1, flagged["stdout"])
        call, = flagged["codex"]
        self.assertEqual(call["argv"][:1], ["install"])
        # After the Claude steps: every claude call made, CLAUDE.md and the settings written.
        self.assertEqual((call["claude_calls"], call["claude_md"], call["settings"]),
                         (len(flagged["claude"]), True, True))
        # The Claude steps are the same with the flag, and without it the output is a part of the flagged one.
        for key in ("claude", "claude_md", "settings"):
            self.assertEqual(flagged[key], plain[key], key)
        lines = iter(flagged["stdout"])
        self.assertTrue(all(line in lines for line in plain["stdout"]), (plain["stdout"], flagged["stdout"]))


if __name__ == "__main__":
    unittest.main()
