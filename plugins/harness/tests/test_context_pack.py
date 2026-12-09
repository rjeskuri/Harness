"""Tests for plugins/harness/lib/harness_lib/context_pack.py (#783)."""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent
PLUGIN = TESTS.parent
REPO_ROOT = PLUGIN.parent.parent
LIB = PLUGIN / "lib"
if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))


class ContextPackTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="harness-ctxpack-")).resolve()
        self.addCleanup(shutil.rmtree, str(self.tmp), True)

    def test_builds_deterministic_ast_pack_with_support_fixtures_and_sliced_design(self) -> None:
        """Extracts referenced paths, AST signatures, *_support.py fixtures, and only relevant docs/design.md
        sections into a deterministic, bounded (<15k token) markdown bundle."""
        from harness_lib import context_pack

        ticket_text = (
            "## Request\n"
            "Update `plugins/harness/lib/harness_lib/routing.py` and `plugins/harness/bin/harness-board` "
            "for asymmetric stage tier routing.\n\n"
            "## Tests that must pass\n"
            "- `plugins/harness/tests/test_pr_findings_triage.py`\n"
            "- `plugins/harness/tests/test_harness_lib_routing.py`\n"
        )
        p1 = context_pack.build_context_pack(str(REPO_ROOT), ticket_text)
        p2 = context_pack.build_context_pack(str(REPO_ROOT), ticket_text)

        # Deterministic output across repeated calls.
        self.assertEqual(p1, p2)

        # Targets resolved and AST signatures extracted.
        self.assertIn("plugins/harness/lib/harness_lib/routing.py", p1["targets"])
        self.assertIn("plugins/harness/bin/harness-board", p1["targets"])
        sig_routing = p1["signatures"]["plugins/harness/lib/harness_lib/routing.py"]
        self.assertIn("def label_tier(", sig_routing)
        self.assertIn("def code_route(", sig_routing)
        self.assertIn("def review_route(", sig_routing)

        # Support fixture automatically discovered from test_pr_findings_triage.py import!
        self.assertIn("plugins/harness/tests/pr_findings_support.py", p1["support_files"])
        self.assertIn("class PostTest", p1["signatures"]["plugins/harness/tests/pr_findings_support.py"])

        # docs/design.md sliced by matching headings rather than dumping the entire 1,076-line document.
        full_design_len = len((REPO_ROOT / "docs" / "design.md").read_text(encoding="utf-8"))
        self.assertTrue(p1["design_sections"], "expected matching docs/design.md sections")
        design_chars = sum(len(s["text"]) for s in p1["design_sections"])
        self.assertLess(design_chars, full_design_len // 2)
        headings = [s["heading"] for s in p1["design_sections"]]
        self.assertTrue(
            any("harness-board" in h or "harness_lib" in h or "Settings" in h for h in headings),
            headings,
        )

        # Strictly bounded under 15k estimated tokens.
        self.assertLessEqual(p1["char_count"], 48000)
        self.assertLess(p1["est_tokens"], 15000)
        self.assertEqual(p1["char_count"], len(p1["markdown"]))

    def test_strict_size_bound_and_non_python_fallback_on_huge_repo(self) -> None:
        """Large files and many design sections are strictly capped under max_chars with truncated=True."""
        from harness_lib import context_pack

        (self.tmp / "src").mkdir()
        (self.tmp / "docs").mkdir()
        big_py = "\n".join(
            f"def func_{i}(alpha: int, beta: str = 'x') -> bool:\n    '''Docstring for func_{i}.'''\n    return True\n"
            for i in range(400)
        )
        (self.tmp / "src" / "huge.py").write_text(big_py, encoding="utf-8")
        (self.tmp / "src" / "notes.md").write_text("# Notes\n" + ("hello world " * 500) + "\n", encoding="utf-8")
        design_text = "\n\n".join(
            f"## Section {i} huge\n" + (f"Details about huge func_{i} " * 80) for i in range(40)
        )
        (self.tmp / "docs" / "design.md").write_text(design_text, encoding="utf-8")

        pack = context_pack.build_context_pack(
            str(self.tmp),
            "Update `src/huge.py` and `src/notes.md` for Section 1 huge.",
            max_chars=4000,
            design_max_chars=1200,
        )
        self.assertLessEqual(len(pack["markdown"]), 4000)
        self.assertTrue(pack["truncated"])
        self.assertIn("src/huge.py", pack["targets"])
        self.assertIn("src/notes.md", pack["targets"])

        # write_context_pack persists markdown deterministically to disk.
        out_path = self.tmp / "cache" / "pack.md"
        written = context_pack.write_context_pack(
            str(self.tmp),
            "Update `src/huge.py`.",
            str(out_path),
            max_chars=4000,
        )
        self.assertTrue(out_path.is_file())
        self.assertEqual(out_path.read_text(encoding="utf-8"), written["markdown"])


if __name__ == "__main__":
    unittest.main()
