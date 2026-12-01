"""Codex materials come from the plugin root the caller selects."""

from __future__ import annotations

import hashlib
import sys
import tempfile
import unittest
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN / "lib"))
from harness_lib import driver_materials as materials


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
