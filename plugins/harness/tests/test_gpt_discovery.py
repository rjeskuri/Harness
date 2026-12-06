"""Public discover and release commands, with synthetic Git and board evidence."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from gitrepo_support import GIT, make_template, run_in_process

TOOL = Path(__file__).resolve().parents[1] / "bin" / "harness-gpt"
FILE_LIMIT = 2 * 1024 * 1024
BRIEF_LIMIT = 64000
SYNTHETIC_KEY = "AKIA" + "Q7R2M5K9T3W8Z4B6"
BRIEF = "Keep the rendered request compatible with its schema.\n"
BOARD = "https://github.com/example/discovery-fixture/issues/"


def digest(data):
    return hashlib.sha256(data).hexdigest()


def capture(kind, source, text):
    return {"kind": kind, "source": source, "captured_at": "2026-01-20T09:15:00Z", "text": text}


class GptDiscovery(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.repo = self.root / "repo"
        self.catalog = self.root / "catalog.json"
        self.calls = self.root / "external-calls"
        home, tmp, bin_dir = (self.root / name for name in ("home", "tmp", "bin"))
        for path in (home, tmp, bin_dir):
            path.mkdir()
        self.env = {
            "HOME": str(home), "TMPDIR": str(tmp), "PATH": str(bin_dir),
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.com",
            "PYTHONDONTWRITEBYTECODE": "1", "DISCOVERY_TEST_CALLS": str(self.calls),
        }
        (bin_dir / "git").symlink_to(GIT)
        (bin_dir / "python3").symlink_to(sys.executable)
        stub = bin_dir / "offline-stub"
        stub.write_text('#!/bin/sh\nprintf "%s\\n" "${0##*/}" >> "$DISCOVERY_TEST_CALLS"\nexit 99\n')
        stub.chmod(0o755)
        for name in ("claude", "codex", "gemini", "gh", "harness-board", "mcp", "curl", "wget"):
            (bin_dir / name).symlink_to(stub)
        self.addCleanup(self.assert_offline)
        make_template(self.repo, self.env)

    def assert_offline(self):
        calls = self.calls.read_text() if self.calls.exists() else ""
        self.assertEqual(calls, "", "discovery invoked an external evidence source or provider")

    def git(self, *args):
        return subprocess.check_output([GIT, *args], cwd=self.repo, env=self.env, text=True).strip()

    def commit(self, files):
        for name, content in files.items():
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        self.git("add", "-A")
        self.git("commit", "-qm", "discovery fixtures")
        return self.git("rev-parse", "HEAD")

    def call(self, *args, input="", in_process=False):
        if in_process:
            # Match a fresh subprocess even after tempfile cached the test runner's TMPDIR.
            with patch.object(tempfile, "tempdir", self.env["TMPDIR"]):
                return run_in_process(TOOL, args, cwd=self.repo, env=self.env, stdin=input)
        return subprocess.run([str(TOOL), *args], cwd=self.repo, env=self.env,
                              input=input, capture_output=True, text=True, timeout=20)

    def discover(self, head, *, paths=(), evidence=(), required=(), relationships=(), brief=BRIEF, in_process=False):
        self.catalog.write_text(json.dumps({"paths": list(paths), "evidence": list(evidence),
                                            "required": list(required), "relationships": list(relationships)}))
        return self.call("discover", "--repo", str(self.repo), "--head", head, "--brief-stdin",
                         "--sources-file", str(self.catalog), "--json", input=brief, in_process=in_process)

    def published(self, process, head, brief=BRIEF):
        self.assertEqual(process.returncode, 0, process.stderr)
        result = json.loads(process.stdout)
        self.assertEqual(result["head"], head)
        bundle = Path(result["bundle"])
        self.assertTrue(bundle.is_absolute(), bundle)
        self.assertTrue(bundle.is_dir() and not bundle.is_symlink(), bundle)
        self.assertTrue(bundle.resolve().is_relative_to(self.root), bundle)
        self.assertFalse(any(path.is_symlink() for path in bundle.rglob("*")), bundle)
        manifest = (bundle / "manifest.json").read_bytes()
        evidence = (bundle / "evidence.json").read_bytes()
        self.assertEqual((bundle / "brief.txt").read_bytes(), brief.encode())
        self.assertEqual(result["manifest_sha256"], digest(manifest))
        self.assertEqual(result["brief_sha256"], digest(brief.encode()))
        self.assertEqual(result["evidence_sha256"], digest(evidence))
        manifest = json.loads(manifest)
        for key in ("missing", "excluded"):
            self.assertEqual(manifest[key], result[key])
        return result, bundle, manifest, json.loads(evidence)

    def test_discover_pins_sources_and_reports_missing_evidence(self):
        older = self.commit({"app.py": b"version = 1\n"})
        files = {"app.py": b"version = 2", "docs/design.md": b"# Request contract\n",
                 "templates/request.md": b"Build the request.\n", "schema/request.yaml": b"type: object\n",
                 "generated/client.py": b"# Generated from request.yaml\n"}
        head = self.commit({**files, "other.py": b"# Unselected committed source\n"})
        (self.repo / "app.py").write_text("version = 3\n")
        absent = "generated/missing.py"
        (self.repo / absent).write_text("# Staged, outside the selected revision\n")
        self.git("add", "app.py", absent)
        (self.repo / "app.py").write_text("version = 4\n")

        evidence = [capture("board", BOARD + "650", '{"number":650,"sections":{"request":"Keep the schema"}}'),
                    capture("epic", BOARD + "647", '{"number":647,"goal":"Plan from supplied sources"}')]
        required = {"kind": "decision", "source": BOARD + "651", "reason": "Board capture was inaccessible"}
        relationships = [
            {"kind": "code_design", "source": "app.py", "target": "docs/design.md"},
            {"kind": "template_schema", "source": "templates/request.md", "target": "schema/request.yaml"},
            {"kind": "generated_consumer", "source": "schema/request.yaml", "target": "generated/client.py"},
            {"kind": "generated_consumer", "source": "schema/request.yaml", "target": absent},
        ]
        p = self.discover(head, paths=[*files, absent], evidence=evidence, required=[required],
                          relationships=relationships)
        result, bundle, manifest, attached = self.published(p, head)
        self.assertEqual(manifest["head"], head)
        self.assertCountEqual(attached, evidence)
        for record in evidence:
            entry = next(e for e in manifest["evidence"] if e["source"] == record["source"])
            for key in ("kind", "captured_at"):
                self.assertEqual(entry[key], record[key])
            self.assertEqual(entry["sha256"], digest(record["text"].encode()))
        self.assertEqual({e["path"] for e in manifest["files"]}, set(files))
        for entry in manifest["files"]:
            name = entry["path"]
            path = bundle / "source" / name
            self.assertFalse(path.is_symlink(), name)
            self.assertEqual(path.read_bytes(), files[name], name)
            self.assertEqual(entry["oid"], self.git("rev-parse", f"{head}:{name}"), name)
            self.assertEqual(entry["sha256"], digest(files[name]), name)
        for name in (absent, "other.py"):
            self.assertFalse((bundle / "source" / name).exists(), name)
        missing = {row["source"]: row["reason"] for row in result["missing"]}
        self.assertEqual(missing[required["source"]], required["reason"])
        self.assertTrue(missing[absent])
        self.assertCountEqual(
            [{key: entry[key] for key in ("kind", "source", "target")} for entry in manifest["relationships"]],
            relationships,
        )

        # A caller can detect a file replaced with the same path from another revision.
        app = bundle / "source" / "app.py"
        app.write_bytes(b"version = 1\n")
        fingerprint = next(entry["sha256"] for entry in manifest["files"] if entry["path"] == "app.py")
        self.assertNotEqual(digest(app.read_bytes()), fingerprint)
        stale = self.discover(older, paths=["app.py"], in_process=True)
        if stale.returncode == 0:
            _, pinned, _, _ = self.published(stale, older)
            self.assertEqual((pinned / "source" / "app.py").read_bytes(), b"version = 1\n")
        else:
            self.assertEqual(stale.stdout, "")
        help_text = self.call("discover", "--help", in_process=True)
        self.assertEqual(help_text.returncode, 0, help_text.stderr)
        self.assertIn("--sources-file", help_text.stdout)

    def test_discovery_never_fetches_unapproved_connectors(self):
        head = self.git("rev-parse", "HEAD")
        connector = capture("connector", "mcp://fixture-notes/plan", "")
        p = self.discover(head, evidence=[connector])
        result, _, _, evidence = self.published(p, head)
        self.assertEqual(evidence, [])
        missing = {item["source"]: item["reason"] for item in result["missing"]}
        self.assertTrue(missing[connector["source"]])

        # An empty catalog still accounts for absent source categories.
        p = self.discover(head, in_process=True)
        result, _, _, evidence = self.published(p, head)
        self.assertEqual(evidence, [])
        self.assertTrue(result["missing"])
        self.assertTrue(all(item["reason"] for item in result["missing"]))

    def test_private_or_oversized_attachment_is_not_exported(self):
        self.env["HARNESS_GPT_OMIT_PRIVATE"] = "1"
        private = "internal/orchid-study.md"
        allowed = capture("board", BOARD + "650", '{"number":650,"sections":{"request":"Public fixture"}}')
        owner_comment = capture("owner_comment", BOARD + "650#issuecomment-7", "Withheld interview detail")
        head = self.commit({"app.py": b"example = 2\n", private: b"Local-only orchid material\n",
                            ".claude/settings.json": b'{"env":{"HARNESS_SENSITIVE_PATHS":"internal"}}'})
        brief = BRIEF + "é" * (BRIEF_LIMIT - len(BRIEF))
        p = self.discover(head, paths=["app.py", private], evidence=[allowed, owner_comment], brief=brief)
        result, bundle, _, evidence = self.published(p, head, brief)
        self.assertEqual(evidence, [allowed])
        self.assertEqual((bundle / "source" / "app.py").read_bytes(), b"example = 2\n")
        self.assertTrue(result["excluded"])
        self.assertFalse((bundle / "source" / private).exists())
        self.assert_hidden(p, bundle, (private, "Local-only orchid material", owner_comment["text"]))

        for label, text, marker in (
            ("secret-shaped", "Example key: " + SYNTHETIC_KEY, SYNTHETIC_KEY),
            ("over 2 MiB", "Oversized fixture!\n".ljust(FILE_LIMIT + 1, " "), "Oversized fixture!"),
        ):
            with self.subTest(attachment=label):
                before = set(bundle.parent.iterdir())
                p = self.discover(head, evidence=[allowed, capture("board", BOARD + "649", text)], in_process=True)
                if p.returncode == 0:
                    result, filtered, _, evidence = self.published(p, head)
                    self.assertTrue(result["excluded"] or result["missing"])
                    self.assert_hidden(p, filtered, (marker,))
                    self.assertEqual(evidence, [allowed])
                else:
                    self.assertEqual(p.stdout, "")
                    self.assertEqual(set(bundle.parent.iterdir()), before)
                    self.assert_hidden(p, None, (marker,))

        for label, brief, hidden in (("secret-shaped", SYNTHETIC_KEY, (SYNTHETIC_KEY,)),
                                     ("over 64000 characters", "x" * (BRIEF_LIMIT + 1), ())):
            with self.subTest(brief=label):
                before = set(bundle.parent.iterdir())
                p = self.discover(head, evidence=[allowed], brief=brief, in_process=True)
                self.assertNotEqual(p.returncode, 0)
                self.assertEqual(p.stdout, "")
                self.assertEqual(set(bundle.parent.iterdir()), before)
                self.assert_hidden(p, None, hidden)

    def assert_hidden(self, process, bundle, hidden):
        visible = [process.stdout.encode(), process.stderr.encode()]
        if bundle is not None:
            visible.extend(path.read_bytes() for path in bundle.rglob("*") if path.is_file())
        for marker in hidden:
            self.assertFalse(any(marker.encode() in data for data in visible), "omitted evidence was exposed")

    def test_release_only_removes_owned_expired_material(self):
        help_text = self.call("release", "--help")
        self.assertEqual(help_text.returncode, 0, help_text.stderr)
        self.assertIn("--bundle", help_text.stdout)
        head = self.git("rev-parse", "HEAD")
        _, first, manifest, _ = self.published(self.discover(head, paths=["README.md"]), head)
        expires = datetime.fromisoformat(manifest["expires_at"].replace("Z", "+00:00"))
        self.assertGreater(expires, datetime.now(timezone.utc))
        _, second, _, _ = self.published(self.discover(head, paths=["README.md"], in_process=True), head)
        self.assertNotEqual(first, second)
        other_manifest = (second / "manifest.json").read_bytes()
        unrelated = first.with_name(first.name + "-unowned")
        unrelated.mkdir()
        sentinel = unrelated / "keep.txt"
        sentinel.write_text("Keep this directory.\n")

        p = self.call("release", "--bundle", str(unrelated), "--json")
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual(sentinel.read_text(), "Keep this directory.\n")

        saved = first.with_name(first.name + "-saved")
        first.rename(saved)
        first.symlink_to(second, target_is_directory=True)
        try:
            p = self.call("release", "--bundle", str(first), "--json", in_process=True)
            self.assertNotEqual(p.returncode, 0)
            self.assertTrue(first.is_symlink())
            self.assertEqual((second / "manifest.json").read_bytes(), other_manifest)
        finally:
            first.unlink(missing_ok=True)
            saved.rename(first)

        p = self.call("release", "--bundle", str(first), "--json", in_process=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        json.loads(p.stdout)
        self.assertFalse(first.exists())
        self.assertEqual((second / "manifest.json").read_bytes(), other_manifest)
        self.assertEqual(sentinel.read_text(), "Keep this directory.\n")
