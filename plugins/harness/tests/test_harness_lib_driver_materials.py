"""Codex materials come from the plugin root the caller selects."""

from __future__ import annotations

import hashlib
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN / "lib"))
from harness_lib import driver_materials as materials

BINDINGS = PLUGIN / "codex" / "bindings"
SPAN = r"`([^`\n]+)`"
# The commands each skill binding must name for the Codex loop (#570): the work loop probes Codex, runs each role
# through `harness-work role`, and publishes a Codex review with `harness-pr findings`; the planner is a role; a
# manual-land PR is landed by the owner with `harness-pr land` from a terminal.
REQUIRED_COMMANDS = {
    "skill-work.md": {
        ("harness-codex", "probe"),
        ("harness-work", "role", "start"),
        ("harness-work", "role", "wait"),
        ("harness-pr", "findings"),
    },
    "skill-plan.md": {("harness-work", "role", "start")},
    "skill-land.md": {("harness-pr", "land")},
}


def binding_commands(text):
    """Each `harness-<tool> [sub [sub [sub]]]` a binding's code spans name: the tool, then its leading lowercase words."""
    found = set()
    for span in re.findall(SPAN, text):
        for match in re.finditer(r"(?<![\w/-])(harness-[a-z]+)((?: [a-z][a-z-]*)*)", span):
            found.add((match[1], *match[2].split()[:3]))
    return found


class DriverMaterialsTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.write("codex/bindings/common.md", "Shared instructions.\n")

    def write(self, relative, content):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def test_render_role_body_binding_and_source_line(self):
        path = self.write("agents/coder.md", "---\nmodel: opus\n---\nRole body.\n")
        self.write("codex/bindings/role-coder.md", "Role binding.\n")
        rendered = materials.render_role(self.root, "coder")
        digest = hashlib.sha256(path.read_bytes()).hexdigest()[:12]
        self.assertEqual(
            rendered.splitlines()[0],
            f"<!-- generated from agents/coder.md {digest} -->",
        )
        self.assertEqual(
            rendered.split("\n\n")[1:],
            ["Role binding.", "Shared instructions.", "Role body.\n"],
        )

    def test_render_skill_frontmatter_and_substitutions(self):
        path = self.write(
            "skills/land/SKILL.md",
            "---\nname: land\ndescription: 'Dash: test'\nallowed-tools:\n  - Bash\n---\n# Land\n\n!\u0060git status\u0060\nText $ARGUMENTS.\n",
        )
        self.write("codex/bindings/skill-land.md", "Skill binding.\n")
        rendered = materials.render_skill(self.root, "land")
        output = self.write("output.md", rendered)
        meta, body = materials.read_source(output)
        self.assertEqual(meta, {"name": "land", "description": "Dash: test"})
        digest = materials.source_digest(path)
        self.assertTrue(
            body.startswith(f"<!-- generated from skills/land/SKILL.md {digest} -->")
        )
        self.assertIn("# Land\n\nSkill binding.\n\nShared instructions.", body)
        self.assertIn("Run `git status` first and read its output.", body)
        self.assertIn("Text the text after $land in the user's message.", body)
        self.assertNotIn("$ARGUMENTS", rendered)
        self.assertNotIn("\n!`", rendered)

    def test_skill_commands_pass_user_arguments(self):
        for name, command in (
            ("standup", "harness-standup"),
            ("work", "harness-work dispatch"),
        ):
            with self.subTest(name=name):
                rendered = materials.render_skill(PLUGIN, name)
                self.assertIn(
                    f"Run `{command}` with the arguments supplied after `${name}` in the user's message",
                    rendered,
                )

    def test_every_agent_and_supported_skill_renders(self):
        for path in (PLUGIN / "agents").glob("*.md"):
            self.assertTrue(
                materials.render_role(PLUGIN, path.stem).endswith(
                    materials.read_source(path)[1]
                )
            )
        skills = {p.parent.name for p in (PLUGIN / "skills").glob("*/SKILL.md")}
        self.assertEqual(set(materials.SUPPORTED_SKILLS), skills - {"cloud"})
        for name in materials.SUPPORTED_SKILLS:
            self.assertIn("# ", materials.render_skill(PLUGIN, name))

    def test_rendering_is_deterministic(self):
        for render, name in (
            (materials.render_role, "coder"),
            (materials.render_skill, "land"),
        ):
            self.assertEqual(render(PLUGIN, name), render(PLUGIN, name))

    def test_unsupported_frontmatter_and_cloud_raise(self):
        for line in (
            "bogus",
            " description: indented",
            "description: |",
            "tools: [Bash, Read]",
        ):
            path = self.write("bad.md", f"---\n{line}\n---\nBody")
            with self.assertRaisesRegex(materials.MaterialError, r"bad\.md:2"):
                materials.read_source(path)
        with self.assertRaisesRegex(materials.MaterialError, "cloud"):
            materials.render_skill(self.root, "cloud")

    def test_sources_and_bindings_stay_in_root(self):
        outside = self.write("outside.md", "---\nname: coder\n---\n")
        root = self.root / "plugin"
        (root / "agents").mkdir(parents=True)
        (root / "agents/coder.md").symlink_to(outside)
        for role in ("coder", "../../outside"):
            with self.assertRaises(materials.MaterialError):
                materials.render_role(root, role)

    def test_work_plan_land_render_with_bindings(self):
        # Dispatch's Codex orchestrator reads render_skill(plugin, "work") on stdin (work_support.assertPrompt), so the
        # work binding here is also the one the dispatched orchestrator follows.
        common = (BINDINGS / "common.md").read_text(encoding="utf-8").strip()
        bindings = {}
        for name in ("work", "plan", "land"):
            path = BINDINGS / f"skill-{name}.md"
            self.assertTrue(path.is_file(), f"missing {path.relative_to(PLUGIN)}")
            bindings[name] = path.read_text(encoding="utf-8").strip()
            self.assertTrue(bindings[name])
        for name, binding in bindings.items():
            with self.subTest(skill=name):
                source = (PLUGIN / f"skills/{name}/SKILL.md").read_text(encoding="utf-8")
                title = re.search(r"^# [^\r\n]+", source, re.MULTILINE)[0]
                rendered = materials.render_skill(PLUGIN, name)
                self.assertIn(f"{title}\n\n{binding}\n\n{common}", rendered)
                for other, text in bindings.items():
                    if other != name:
                        self.assertNotIn(text, rendered)

    def test_binding_commands_exist(self):
        by_file = {
            path.name: binding_commands(path.read_text(encoding="utf-8"))
            for path in sorted(BINDINGS.glob("*.md"))
        }
        for name, required in REQUIRED_COMMANDS.items():
            with self.subTest(binding=name):
                self.assertIn(name, by_file)
                named = {c[: len(r)] for c in by_file[name] for r in required}
                self.assertLessEqual(required, named, f"{name} names {sorted(by_file[name])}")
        work = by_file.get("skill-work.md") and (BINDINGS / "skill-work.md").read_text(encoding="utf-8")
        self.assertTrue(
            any(
                span.startswith("harness-pr findings") and "--review-run" in span
                for span in re.findall(SPAN, work or "")
            ),
            "the work binding publishes the review with `harness-pr findings ... --review-run`",
        )
        for tool, *words in sorted(set().union(*by_file.values())):
            with self.subTest(command=" ".join([tool, *words])):
                exe = PLUGIN / "bin" / tool
                self.assertTrue(exe.is_file(), f"no {tool} in bin")
                done = subprocess.run(
                    [str(exe), *words, "--help"],
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertEqual(done.returncode, 0, done.stderr[-500:])

    def test_gemini_work_skill_uses_bare_harness_commands_not_absolute_release_paths(self):
        rendered = materials.render_skill(PLUGIN, "work", provider="gemini")
        self.assertIn("harness-gemini probe", rendered)
        self.assertIn("harness-board ready", rendered)
        self.assertNotIn(str(PLUGIN.resolve() / "bin"), rendered)
        self.assertNotIn("Use that same absolute bin directory", rendered)

        # Simulate rendering from a versioned ~/.claude/harness/releases/<ts>/ snapshot.
        release_root = self.root / "releases" / "20261218T000000Z-abc123"
        (release_root / "skills" / "work").mkdir(parents=True)
        (release_root / "gemini" / "bindings").mkdir(parents=True)
        (release_root / "skills" / "work" / "SKILL.md").write_text(
            (PLUGIN / "skills" / "work" / "SKILL.md").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        for name in ("skill-work.md", "host.md"):
            (release_root / "gemini" / "bindings" / name).write_text(
                (PLUGIN / "gemini" / "bindings" / name).read_text(encoding="utf-8"),
                encoding="utf-8",
            )
        from_release = materials.render_skill(release_root, "work", provider="gemini")
        self.assertIn("harness-gemini probe", from_release)
        self.assertIn("harness-board ready", from_release)
        self.assertNotIn("20261218T000000Z-abc123", from_release)
        self.assertNotIn(str(release_root.resolve() / "bin"), from_release)
        self.assertNotIn("Use that same absolute bin directory", from_release)
