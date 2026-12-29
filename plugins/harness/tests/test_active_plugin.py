"""Tests for the active-plugin atomic snapshot and the narrowed boundary digest (#786)."""
from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent
PLUGIN = TESTS.parent
LIB = PLUGIN / "lib"
if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))
if str(TESTS) not in sys.path:
    sys.path.insert(0, str(TESTS))


class ActivePluginSnapshotTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="harness-active-plugin-")).resolve()
        self.addCleanup(shutil.rmtree, str(self.tmp), True)

    def _make_checkout(self) -> Path:
        checkout = self.tmp / "checkout"
        plugin = checkout / "plugins" / "harness"
        (plugin / "hooks").mkdir(parents=True)
        (plugin / "bin").mkdir(parents=True)
        (plugin / "lib" / "harness_lib").mkdir(parents=True)
        (plugin / "hooks" / "gemini_pretool.py").write_text("# v1 hook\n", encoding="utf-8")
        (plugin / "bin" / "harness-work").write_text("#!/usr/bin/env python3\n# v1\n", encoding="utf-8")
        (plugin / "lib" / "harness_lib" / "gemini_role.py").write_text("# v1 role\n", encoding="utf-8")
        (plugin / "lib" / "harness_lib" / "gemini_readiness.py").write_text("# v1 readiness\n", encoding="utf-8")
        (plugin / "lib" / "harness_lib" / "providers.py").write_text("# v1 providers\n", encoding="utf-8")
        return checkout

    def test_atomic_snapshot_isolates_live_files_from_checkout_edits(self) -> None:
        from harness_lib import active_plugin

        checkout = self. _make_checkout()
        harness_root = self.tmp / "harness_home"
        snap = active_plugin.publish_snapshot(checkout, harness_root=harness_root, commit_sha="abc123456789")
        link = harness_root / "active-plugin"
        self.assertTrue(link.is_symlink())
        self.assertTrue((link / "hooks" / "gemini_pretool.py").is_file())
        self.assertEqual((link / "hooks" / "gemini_pretool.py").read_text(encoding="utf-8"), "# v1 hook\n")

        # Mutating the checkout (e.g., switching to a t/* branch) MUST NOT mutate active-plugin!
        (checkout / "plugins" / "harness" / "hooks" / "gemini_pretool.py").write_text("# branch edit\n", encoding="utf-8")
        self.assertEqual((link / "hooks" / "gemini_pretool.py").read_text(encoding="utf-8"), "# v1 hook\n")

        # Publishing a new snapshot atomically swaps active-plugin and prunes beyond KEEP_RELEASES.
        for idx in range(7):
            active_plugin.publish_snapshot(checkout, harness_root=harness_root, commit_sha=f"sha{idx:08d}")
        self.assertEqual((link / "hooks" / "gemini_pretool.py").read_text(encoding="utf-8"), "# branch edit\n")
        releases = [p for p in (harness_root / "releases").iterdir() if p.is_dir()]
        self.assertLessEqual(len(releases), active_plugin.KEEP_RELEASES)
        self.assertTrue(Path(snap["active_link"]).is_symlink())

    def test_narrowed_boundary_digest_ignores_non_boundary_helpers(self) -> None:
        from harness_lib import gemini_readiness

        checkout = self._make_checkout()
        plugin = checkout / "plugins" / "harness"
        before = gemini_readiness.boundary_digest(plugin)
        self.assertIsNotNone(before)

        # Editing non-boundary helper providers.py MUST NOT invalidate boundary_sha256!
        (plugin / "lib" / "harness_lib" / "providers.py").write_text("# non-boundary edit\n", encoding="utf-8")
        after_helper = gemini_readiness.boundary_digest(plugin)
        self.assertEqual(after_helper, before)

        # Editing security-boundary gemini_pretool.py or gemini_role.py MUST invalidate boundary_sha256!
        (plugin / "hooks" / "gemini_pretool.py").write_text("# boundary hook changed\n", encoding="utf-8")
        after_hook = gemini_readiness.boundary_digest(plugin)
        self.assertNotEqual(after_hook, before)

        (plugin / "hooks" / "gemini_pretool.py").write_text("# v1 hook\n", encoding="utf-8")
        (plugin / "lib" / "harness_lib" / "gemini_role.py").write_text("# boundary role changed\n", encoding="utf-8")
        after_role = gemini_readiness.boundary_digest(plugin)
        self.assertNotEqual(after_role, before)


if __name__ == "__main__":
    unittest.main()
