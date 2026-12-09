"""Tests for epic contract & sibling ruling propagation (`harness_lib/epic_contracts.py`) (#788)."""
from __future__ import annotations

import json
import os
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


class EpicContractsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="harness-epic-contracts-")).resolve()
        self.addCleanup(shutil.rmtree, str(self.tmp), True)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self.state = self.tmp / "state"
        self.state.mkdir()

    def _write(self, path: Path, content: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def test_collects_sibling_rulings_and_epic_contracts_in_order(self) -> None:
        from harness_lib import epic_contracts

        # Epic contract file in docs/contracts/epic-784.md
        self._write(
            self.repo / "docs" / "contracts" / "epic-784.md",
            "# Epic 784 Contract\n- Checkpoint schema lives at tickets/<N>.loop.json\n- Exit code 9 means manual-land\n",
        )
        # Sibling #786 cache + persisted rulings.json under parent epic #784
        self._write(
            self.state / "tickets" / "786.json",
            json.dumps({
                "number": 786,
                "title": "Failover",
                "status": "closed",
                "parent": {"number": 784, "title": "Autonomous Epic"},
                "comments": [
                    {"body": "Notes:\n### Rulings\n- Ruling: Failover order is claude -> gemini -> codex.\n"},
                ],
            }),
        )
        self._write(
            self.state / "reviews" / "786" / "rulings.json",
            json.dumps([
                "Ruling: Active plugin snapshot updates atomically via symlink rename.",
                "Ruling: Failover order is claude -> gemini -> codex.",  # duplicate -> deduped
            ]),
        )
        # Unrelated sibling under epic #999 (must NOT leak into epic #784)
        self._write(
            self.state / "tickets" / "901.json",
            json.dumps({
                "number": 901,
                "title": "Other epic",
                "status": "closed",
                "parent": {"number": 999, "title": "Other"},
            }),
        )
        self._write(
            self.state / "reviews" / "901" / "rulings.json",
            json.dumps(["Ruling: Unrelated epic secret decision."]),
        )
        # Current ticket #788 under epic #784
        self._write(
            self.state / "tickets" / "788.json",
            json.dumps({
                "number": 788,
                "title": "Propagate rulings",
                "status": "in-progress",
                "parent": {"number": 784, "title": "Autonomous Epic"},
            }),
        )

        epic_body = (
            "## Goal\nUnattended execution.\n\n"
            "## Contract\n"
            "- Never mutate module-level dicts in harness_lib.\n"
            "- Python 3.9+ stdlib only.\n\n"
            "## Out of scope\nNothing.\n"
        )
        bundle = epic_contracts.collect_epic_context(
            str(self.repo),
            str(self.state),
            788,
            epic_number=784,
            epic_body=epic_body,
        )
        self.assertEqual(bundle["epic"], 784)
        self.assertIn("tickets/<N>.loop.json", bundle["contract_file_text"])
        self.assertIn("Never mutate module-level dicts", bundle["epic_contract_section"])
        rulings = bundle["sibling_rulings"]
        self.assertEqual(len(rulings), 2, rulings)
        self.assertTrue(any("Failover order" in r["text"] for r in rulings))
        self.assertTrue(any("symlink rename" in r["text"] for r in rulings))
        self.assertFalse(any("Unrelated epic" in r["text"] for r in rulings))

        rendered = epic_contracts.render_epic_context(bundle, max_chars=4000)
        self.assertIn("## Epic #784 contract & sibling rulings", rendered)
        self.assertIn("Never mutate module-level dicts", rendered)
        self.assertIn("Exit code 9 means manual-land", rendered)
        self.assertIn("#786", rendered)
        self.assertLessEqual(len(rendered), 4000)

    def test_empty_when_no_epic_or_rulings(self) -> None:
        from harness_lib import epic_contracts

        bundle = epic_contracts.collect_epic_context(str(self.repo), str(self.state), 500)
        self.assertIsNone(bundle["epic"])
        self.assertEqual(bundle["sibling_rulings"], [])
        self.assertEqual(epic_contracts.render_epic_context(bundle), "")

    def test_extracts_rulings_from_markdown_notes(self) -> None:
        from harness_lib import epic_contracts

        md = (
            "## Notes\n"
            "### Rulings\n"
            "- Ruling: Use --role instead of --stage on harness-board tier.\n"
            "Ruling: Keep default reprove ephemeral.\n"
            "### Low findings\n"
            "- Not a ruling line.\n"
        )
        found = epic_contracts.extract_rulings_from_text(md)
        self.assertEqual(
            found,
            [
                "Ruling: Use --role instead of --stage on harness-board tier.",
                "Ruling: Keep default reprove ephemeral.",
            ],
        )


if __name__ == "__main__":
    unittest.main()
