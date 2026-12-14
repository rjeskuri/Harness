"""Exercise the GPT entry point with a real repository and a fake Codex executable."""
from __future__ import annotations

from collections import Counter
import json
import os
import runpy
from unittest.mock import patch
import shlex
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True  # loading the lib and the tool must not leave __pycache__ in the checkout

from gitrepo_support import GIT, run_in_process  # noqa: E402

PLUGIN = Path(__file__).resolve().parents[1]
TOOL = PLUGIN / "bin" / "harness-gpt"
FILE_LIMIT = 2 * 1024 * 1024
AWS_KEY = "AKIA" + "Q7R2M5K9T3W8Z4B6"  # split so this file holds no whole key
SOL_CLEAN = '{"findings":[],"prior_fixed":[]}'
ATTACH_ROOTS = "HARNESS_GPT_ATTACH_ROOTS"
# A pass-through git that logs each command line and every line fed to a --batch or --stdin command, so a test can
# show which blobs the tool asked Git for.
TRACED_GIT = r"""#!/usr/bin/env python3
import json, os, subprocess, sys
REAL, LOG = @REAL@, @LOG@
args = sys.argv[1:]


def note(fed):
    with open(LOG, "a") as log:
        log.write(json.dumps({"argv": args, "stdin": fed}) + "\n")


if not any(a.startswith(("--batch", "--stdin")) for a in args):
    note("")
    os.execv(REAL, [REAL, *args])
child = subprocess.Popen([REAL, *args], stdin=subprocess.PIPE)
for line in iter(sys.stdin.buffer.readline, b""):
    note(line.decode("utf-8", "replace"))
    child.stdin.write(line)
    child.stdin.flush()
child.stdin.close()
sys.exit(child.wait())
"""


def asks_never(args):
    """codex-cli 0.174.0 exec ignores the root `-a never`: the policy also follows `exec` as a session flag (#602)."""
    after = args[args.index("exec") + 1:]
    return ("-c", 'approval_policy="never"') in zip(after, after[1:])


class Gpt(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo = self.root / "project"
        self.repo.mkdir()
        self.log = self.root / "call.json"
        fake = self.root / "codex"
        fake.write_text("""#!/usr/bin/env python3
import hashlib, json, pathlib, sys
args = sys.argv[1:]
if args == ["login", "status"]:
    sys.exit(0)
root = pathlib.Path.cwd()
receipt = {"args": args, "input": sys.stdin.read(), "files": sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())}
# What the provider is given, byte for byte: each file's git blob id and size, and its text.
receipt["blobs"], receipt["contents"] = {}, {}
for name in receipt["files"]:
    data = (root / name).read_bytes()
    receipt["blobs"][name] = {"oid": hashlib.sha1(b"blob %d\\0" % len(data) + data).hexdigest(), "size": len(data)}
    receipt["contents"][name] = data.decode("utf-8", "replace")
if (root / "changes.diff").exists():
    receipt["patch"] = (root / "changes.diff").read_bytes().decode()
if "--output-schema" in args:
    receipt["schema"] = json.loads(pathlib.Path(args[args.index("--output-schema") + 1]).read_text())
pathlib.Path(__file__).with_name("call.json").write_text(json.dumps(receipt))
if "--json" in args:
    print(json.dumps({"type": "thread.started", "thread_id": "550e8400-e29b-41d4-a716-446655440000"}))
reply = pathlib.Path(__file__).with_name("reply.json")
checked = reply.read_text() if reply.exists() else '{"findings":[],"prior_fixed":[]}'
pathlib.Path(args[args.index("-o") + 1]).write_text(checked if "--output-schema" in args else "Architecture advice")
""")
        fake.chmod(0o755)
        # Isolate the fake provider and temporary repositories from host settings and credentials.
        (self.root / "env").symlink_to("/usr/bin/env")
        (self.root / "git").symlink_to(GIT)
        (self.root / "python3").symlink_to(sys.executable)
        self.env = {"PATH": str(self.root), "HOME": str(self.root / "owner"),
                    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "PYTHONDONTWRITEBYTECODE": "1"}
        self.git("init", "-q", "-b", "main")
        for name in ("app.py", ".env", "credentials/example.py", "secrets.yaml", "aws-credentials.toml", "service-account-prod-us.yaml"):
            p = self.repo / name
            p.parent.mkdir(exist_ok=True)
            p.write_text("example = 1\n")
        self.git("add", ".")
        self.git("commit", "-qm", "baseline")
        self.git("switch", "-qc", "t/1-example")

    def git(self, *args):
        return subprocess.check_output(["git", "-c", "user.name=Test", "-c", "user.email=test@example.com",
                                        "-c", "commit.gpgsign=false", *args], cwd=self.repo, env=self.env, text=True).strip()

    def call(self, *args, input=None, env=None):
        return subprocess.run([str(TOOL), *args], cwd=self.repo, env=env or self.env,
                              capture_output=True, text=True, input=input, timeout=30)

    def received(self):
        """The fake Codex's receipt of its last call, with the inventory beside source/ parsed (None without one)."""
        call = json.loads(self.log.read_text())
        text = call["contents"].get("inventory.json")
        call["inventory"] = json.loads(text) if text is not None else None
        return call

    def traced_env(self):
        """self.env with TRACED_GIT first on PATH, and the log it writes."""
        folder, log = self.root / "traced", self.root / "git.jsonl"
        folder.mkdir()
        script = folder / "git"
        script.write_text(TRACED_GIT.replace("@REAL@", repr(GIT)).replace("@LOG@", repr(str(log))))
        script.chmod(0o755)
        return dict(self.env, PATH=str(folder) + os.pathsep + self.env["PATH"]), log

    def local_omissions(self, revision):
        """The local-only diagnostic for `revision`: {path: category} of every path the snapshot left out."""
        common = (self.repo / self.git("rev-parse", "--git-common-dir")).resolve()
        detail = json.loads((common / "harness-gpt" / f"omitted-{revision}.json").read_text())
        self.assertEqual(detail["revision"], revision)
        return {entry["path"]: entry["category"] for entry in detail["omitted"]}

    def test_repo_review_is_astra_and_only_sees_snapshot(self):
        (self.repo / "private.py").write_text("ignored by snapshot")
        p = self.call("repo-review")
        self.assertEqual(p.returncode, 0, p.stderr)
        call = json.loads(self.log.read_text())
        self.assertIn("source/app.py", call["files"])
        self.assertFalse(any(".env" in x or "credentials" in x or "service-account" in x or "secrets.yaml" in x or "private.py" in x for x in call["files"]))
        self.assertIn("gpt-6.3-astra", call["args"])
        self.assertEqual(call["args"][:4], ["--no-daemon", "-a", "never", "exec"])
        self.assertTrue(asks_never(call["args"]), call["args"])
        self.assertIn("--ignore-rules", call["args"])

    def configure_attachment_roots(self, **settings):
        self.env["ATTACHMENT_FIXTURES"] = str(self.root)
        roots = (Path(self.env["HOME"]) / "synthetic reports", self.root / "other reports")
        for root in roots:
            root.mkdir(parents=True, exist_ok=True)
        settings_path = self.repo / ".claude" / "settings.json"
        settings_path.parent.mkdir(exist_ok=True)
        settings_path.write_text(json.dumps({"env": {
            ATTACH_ROOTS: "$HOME/synthetic reports,${ATTACHMENT_FIXTURES}/other reports", **settings,
        }}))
        self.git("add", ".claude/settings.json")
        self.git("commit", "-qm", "configure report roots")
        return roots

    def consult(self, *args, attachments=(), env=None, input=None, in_process=False):
        self.log.unlink(missing_ok=True)
        argv = [*args, "--repo", str(self.repo)]
        for attachment in attachments:
            argv.extend(("--attach", str(attachment)))
        if in_process:
            return run_in_process(TOOL, argv, stdin=input or "", cwd=self.repo, env=env or self.env)
        return self.call(*argv, env=env, input=input)

    def assert_attachment_refused(self, result, reason):
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertEqual(result.stdout, "")
        self.assertFalse(self.log.exists(), "Codex received a consultation despite the refusal")
        self.assertNotIn("Traceback", result.stderr)
        self.assertNotIn(AWS_KEY, result.stderr)
        self.assertRegex(result.stderr.lower(), reason)

    def test_explicit_attachments_reach_each_consultation_as_private(self):
        first, second = self.configure_attachment_roots(HARNESS_SENSITIVE_PATHS="internal", HARNESS_CODEX_DATA="allow")
        line = b"repeatable measurement\n"
        reports = {first / "observations.md": "# Observations\r\nCafé ☕".encode(),
                   second / "measurements.txt": (line * (FILE_LIMIT // len(line) + 1))[:FILE_LIMIT]}
        for report, content in reports.items():
            report.write_bytes(content)
        (first / "unselected.md").write_text("An unselected fixture must stay local.\n")
        base = self.git("rev-parse", "HEAD")
        (self.repo / "app.py").write_bytes(b"example = 2\n")
        self.git("commit", "-qam", "reviewable change")
        head = self.git("rev-parse", "HEAD")
        (self.repo / "app.py").write_bytes(b"example = 'working tree'\n")

        for index, args in enumerate((("architect", "--brief", "Evaluate the fixture"), ("repo-review",),
                                      ("check", "--head", head, "--base", base))):
            with self.subTest(mode=args[0]):
                result = self.consult(*args, attachments=reports, in_process=index > 0)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(self.log.is_file(), "no consultation reached Codex")
                given = self.received()
                self.assertEqual(given["contents"]["source/app.py"], "example = 2\n")
                inventory = given["inventory"]
                self.assertIsNotNone(inventory)
                self.assertEqual(inventory["revision"], head)
                entries = inventory.get("files", []) + inventory.get("attachments", [])
                for report, expected in reports.items():
                    copied = [name for name in given["files"] if Path(name).name == report.name]
                    self.assertEqual(len(copied), 1, report.name)
                    self.assertTrue(given["contents"][copied[0]].encode() == expected, f"bytes changed for {report.name}")
                    listed = [entry for entry in entries if Path(entry.get("path", "")).name == report.name]
                    self.assertEqual(len(listed), 1, report.name)
                    entry = listed[0]
                    self.assertTrue(entry.get("private") is True or entry.get("visibility") == "private"
                                    or entry.get("reason") in {"private", "private_attachment"}, entry)
                self.assertNotIn("unselected.md", json.dumps(entries))
                self.assertFalse(any(Path(name).name == "unselected.md" for name in given["files"]))

    def test_private_reports_require_both_a_configured_root_and_an_explicit_attachment(self):
        root = Path(self.env["HOME"]) / "synthetic reports"
        root.mkdir(parents=True)
        report = root / "observations.md"
        report.write_text("Only an explicitly requested fixture may be sent.\n")
        with self.subTest("no configured root"):
            result = self.consult("repo-review", attachments=(report,))
            self.assert_attachment_refused(result, r"root|allowlist")

        self.configure_attachment_roots()
        with self.subTest("configured root but no attachment requested"):
            result = self.consult("repo-review", in_process=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            given = self.received()
            self.assertEqual([entry["path"] for entry in given["inventory"]["files"]], ["app.py"])
            self.assertNotIn(report.name, json.dumps(given))

    def test_invalid_attachments_refuse_the_entire_consultation(self):
        root, _ = self.configure_attachment_roots(HARNESS_CODEX_DATA="allow")
        safe = root / "observations.md"
        safe.write_text("# A permitted fixture\n")
        sibling = root.with_name(root.name + " extra")
        sibling.mkdir()
        outside = sibling / "outline.md"
        outside.write_text("# A fixture outside the roots\n")
        link = root / "alias.md"
        link.symlink_to(safe)
        nested = root / "nested"
        nested.mkdir()
        (nested / "summary.md").write_text("# A fixture inside the roots\n")
        (root / "alias").symlink_to(nested, target_is_directory=True)
        (root / "measurements.txt").write_bytes(b"x" * FILE_LIMIT + b"\n")
        (root / "analysis.md").write_bytes(b"text\0with a NUL\n")
        (root / "excerpt.txt").write_bytes(b"text\xffwith invalid UTF-8\n")
        (root / "sample.md").write_text(f"Synthetic credential shape: {AWS_KEY}\n")

        outside_reason = r"outside|not (?:under|within|inside|allowed)|escapes?"
        nontext_reason = r"text|binary|encoding|decod|utf-?8|nul"
        cases = (
            ("outside with a shared prefix", outside, outside_reason),
            ("parent traversal", root / ".." / outside.relative_to(root.parent), outside_reason),
            ("linked file inside the root", link, r"symlink|symbolic link|non.?regular|not (?:a )?regular"),
            ("linked directory inside the root", root / "alias" / "summary.md", r"symlink|symbolic link"),
            ("one byte over the file bound", root / "measurements.txt", r"too large|size|bytes?|mib|limit"),
            ("NUL in Markdown", root / "analysis.md", nontext_reason),
            ("invalid UTF-8", root / "excerpt.txt", nontext_reason),
            ("secret-shaped content", root / "sample.md", r"secret|credential"),
        )
        for index, (label, path, reason) in enumerate(cases):
            with self.subTest(label):
                result = self.consult("repo-review", attachments=(safe, path), in_process=index > 0)
                self.assert_attachment_refused(result, reason)

        base = self.git("rev-parse", "HEAD")
        (self.repo / "app.py").write_bytes(b"example = 2\n")
        self.git("commit", "-qam", "reviewable change")
        for args in (("architect",), ("check", "--head", self.git("rev-parse", "HEAD"), "--base", base)):
            with self.subTest(mode=args[0], invalid="secret-shaped content"):
                result = self.consult(*args, attachments=(safe, root / "sample.md"), in_process=True)
                self.assert_attachment_refused(result, r"secret|credential")

    def test_attaching_a_clean_report_preserves_consent_and_the_brief_scan(self):
        root, _ = self.configure_attachment_roots(HARNESS_SENSITIVE_PATHS="internal")
        report = root / "observations.md"
        report.write_text("# A clean fixture\n")
        granted = dict(self.env, HARNESS_CODEX_DATA="allow")
        cases = (
            ("consent for Gemini only", dict(self.env, HARNESS_GEMINI_DATA="allow"), "Review the fixture", r"harness_codex_data"),
            ("GPT disabled", dict(granted, HARNESS_GPT="off"), "Review the fixture", r"harness_gpt=off"),
            ("secret-shaped brief", granted, "Synthetic credential shape: " + AWS_KEY, r"brief.*secret|secret.*brief"),
        )
        for index, (label, env, brief, reason) in enumerate(cases):
            with self.subTest(label):
                result = self.consult("repo-review", "--brief-stdin", attachments=(report,), env=env,
                                      input=brief, in_process=index > 0)
                self.assert_attachment_refused(result, reason)

    def test_snapshot_rejects_credential_documents_before_reading_blobs(self):
        module = runpy.run_path(str(TOOL))
        original = module["git"]
        forbidden = set()
        names = ["prod-credentials.md", "service-account-prod-us.yaml"]
        for name in names:
            (self.repo / name).write_text("test fixture for " + name)
            self.git("add", name)
            forbidden.add(self.git("rev-parse", ":" + name))
        self.git("commit", "-qm", "credential filename fixtures")

        def traced(repo, *argv):
            if argv[:2] == ("cat-file", "blob"):
                self.assertNotIn(argv[2], forbidden)
            return original(repo, *argv)

        with patch.dict(module["snapshot"].__globals__, git=traced):
            files, _ = module["snapshot"](self.repo, self.git("rev-parse", "HEAD"), self.root / "copy", [])
        self.assertIn("app.py", files)
        self.assertTrue(set(names).isdisjoint(files))

    def test_architect_for_a_new_directory(self):
        p = self.call("architect", "--repo", str(self.root / "future"), "--brief", "Python task tracker")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("Python task tracker", json.loads(self.log.read_text())["input"])
        self.assertFalse((self.root / "future").exists())

    def test_cmux_architect_continues_its_session_only(self):
        cmux = self.root / "cmux"
        cmux.write_text("#!/usr/bin/env python3\nimport json, pathlib, sys\n"
                        "pathlib.Path(__file__).with_name('split.json').write_text(json.dumps(sys.argv[1:]))")
        cmux.chmod(0o755)
        self.env.update(CMUX_WORKSPACE_ID="workspace:17", CMUX_SURFACE_ID="surface:30", TMPDIR=str(self.root))
        p = self.call("architect", "--terminal", "--brief", "A project; touch nope")
        self.assertEqual(p.returncode, 0, p.stderr)
        argv = json.loads((self.root / "split.json").read_text())
        self.assertIn("workspace:17", argv)
        self.assertIn("surface:30", argv)
        command = argv[argv.index("--command") + 1]
        self.assertNotIn("touch nope", command)
        folder = Path(shlex.split(command)[1])
        reply = subprocess.run(["/bin/sh", "-c", command], env=dict(self.env, TMPDIR="/tmp"), input="What about storage?\n/exit\n",
                               capture_output=True, text=True)
        self.assertEqual(reply.returncode, 0, reply.stderr)
        call = json.loads(self.log.read_text())
        self.assertEqual(call["args"][:4], ["--no-daemon", "-a", "never", "exec"])
        self.assertTrue(asks_never(call["args"]), call["args"])
        self.assertIn("--ignore-user-config", call["args"])
        self.assertIn("--ignore-rules", call["args"])
        self.assertNotIn("--ephemeral", call["args"])
        self.assertEqual(call["args"][call["args"].index("resume") + 1], "550e8400-e29b-41d4-a716-446655440000")
        self.assertEqual(call["input"], "What about storage?")
        # The conversation's folder keeps the revision's inventory beside source/ until /exit removes it.
        self.assertIn("inventory.json", call["files"])
        self.assertEqual(json.loads(call["contents"]["inventory.json"])["revision"], self.git("rev-parse", "HEAD"))
        self.assertFalse(folder.exists())

    def test_committed_sensitive_rule_survives_worktree_edit(self):
        settings = self.repo / ".claude" / "settings.json"
        settings.parent.mkdir()
        settings.write_text(json.dumps({"env": {"HARNESS_SENSITIVE_PATHS": "app.py"}}))
        self.git("add", ".claude/settings.json")
        self.git("commit", "-qm", "protected source")
        settings.write_text("{}")
        p = self.call("repo-review")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertNotIn("source/app.py", json.loads(self.log.read_text())["files"])

    def test_check_preserves_missing_final_newline(self):
        (self.repo / ".gitattributes").write_text("app.py -diff\n")
        self.git("add", ".gitattributes")
        (self.repo / "app.py").write_bytes(b"first")
        self.git("commit", "-qam", "no final newline")
        base = self.git("rev-parse", "HEAD")
        (self.repo / "app.py").write_bytes(b"second")
        self.git("commit", "-qam", "change")
        p = self.call("check", "--head", self.git("rev-parse", "HEAD"), "--base", base)
        self.assertEqual(p.returncode, 0, p.stderr)
        patch = json.loads(self.log.read_text())["patch"]
        self.assertIn("-first\n", patch)
        self.assertIn("+second\n", patch)
        self.assertEqual(patch.count("No newline at end of file"), 2)

    def test_check_keeps_five_unrated_findings_and_passes_prior_fixed(self):
        """#534: Sol's findings carry no severity (the schema Codex is given asks for path, line and body), at most
        five of them are kept in Sol's order, and prior_fixed is passed through as Sol gave it."""
        (self.repo / "app.py").write_text("".join(f"v{i} = {i}\n" for i in range(1, 9)))
        self.git("commit", "-qam", "eight values")
        head, base = self.git("rev-parse", "HEAD"), self.git("rev-parse", "main")

        def found(i):
            return {"path": "app.py", "line": i, "body": f"v{i} is read before it is set, so the export is wrong."}

        rows = [  # name, Sol's findings, its prior-blocker calls
            ("seven findings", [found(i) for i in (4, 1, 7, 2, 8, 3, 6)], [True, False, True]),
            ("three findings", [found(i) for i in (6, 2, 5)], [False]),
            ("five findings", [found(i) for i in (3, 1, 4, 5, 2)], [False, False]),
        ]
        for name, findings, prior in rows:
            with self.subTest(name):
                (self.root / "reply.json").write_text(json.dumps({"findings": findings, "prior_fixed": prior}))
                p = self.call("check", "--head", head, "--base", base)
                self.assertEqual(p.returncode, 0, p.stderr)
                out = json.loads(p.stdout)
                self.assertEqual((out["head"], out["model"]), (head, "gpt-6.2-sol"))
                self.assertEqual(out["findings"], findings[:5])
                self.assertEqual(out["prior_fixed"], prior)
                item = json.loads(self.log.read_text())["schema"]["properties"]["findings"]["items"]
                self.assertNotIn("severity", item["properties"])
                self.assertEqual(sorted(item["required"]), ["body", "line", "path"])

    def test_sol_check_off_calls_no_codex_and_clears_prior_blockers(self):
        (self.repo / "app.py").write_text("example = 2\n")
        self.git("commit", "-qam", "change")
        brief = json.dumps({"request": "r", "prior_blockers": [{"path": "app.py", "line": 1, "severity": "medium",
                                                                 "body": "b"}] * 2})
        home = self.root / "home"
        for label, env in (("env switch", dict(self.env, HARNESS_SOL_CHECK="off")),
                           ("file switch", dict(self.env, HOME=str(home)))):
            with self.subTest(label):
                if label == "file switch":
                    (home / ".claude" / "harness").mkdir(parents=True)
                    (home / ".claude" / "harness" / "sol-check-off").write_text("")
                p = subprocess.run([str(TOOL), "check", "--head", self.git("rev-parse", "HEAD"),
                                    "--base", self.git("rev-parse", "main"), "--brief-stdin"],
                                   cwd=self.repo, env=env, input=brief, capture_output=True, text=True)
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertEqual(json.loads(p.stdout), {"head": self.git("rev-parse", "HEAD"), "model": "gpt-6.2-sol",
                                                        "findings": [], "prior_fixed": [True, True]})
                self.assertFalse(self.log.exists())

    def test_check_uses_sol_and_refuses_unreviewable_change(self):
        (self.repo / "app.py").write_text("example = 2\n")
        self.git("commit", "-qam", "change")
        p = self.call("check", "--head", self.git("rev-parse", "HEAD"), "--base", self.git("rev-parse", "main"))
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout)["findings"], [])
        args = json.loads(self.log.read_text())["args"]
        self.assertEqual(args[:4], ["--no-daemon", "-a", "never", "exec"])
        self.assertTrue(asks_never(args), args)
        self.assertIn("gpt-6.2-sol", args)
        (self.repo / ".env").write_text("fixture changed")
        self.git("commit", "-qam", "excluded")
        self.log.unlink()
        p = self.call("check", "--head", self.git("rev-parse", "HEAD"), "--base", self.git("rev-parse", "main"))
        self.assertNotEqual(p.returncode, 0)
        self.assertFalse(self.log.exists())

    def test_legacy_consultations_share_revision_inventory(self):
        """architect, repo-review and check, called as before, give Codex the same filtered source and, beside source/,
        an inventory.json naming each supplied file by its committed blob, mode, size and inclusion reason, with the
        bounds and the omissions as counts by category; a worktree edit, a staged file and an untracked file reach
        neither."""
        settings = self.repo / ".claude" / "settings.json"
        settings.parent.mkdir()
        settings.write_text(json.dumps({"env": {"HARNESS_SENSITIVE_PATHS": "internal"}}))
        edge = b"# padding line\n" * (FILE_LIMIT // 15)
        edge += b"#" * (FILE_LIMIT - len(edge) - 1) + b"\n"
        tree = {"Makefile": b"all:\n\ttrue\n", "bin/tool": b"#!/bin/sh\necho tool\n", "docs/guide.md": b"# Guide\n",
                "edge.py": edge,                        # exactly the per-file bound: supplied
                "big.py": edge + b"\n",                 # one byte over it
                "internal/plan.md": b"# Plan\n",        # the committed sensitive pattern
                "otter.png": b"not an image\n",
                "blob.py": b"\xff\xfe undecodable\n",
                "token.py": f"KEY = '{AWS_KEY}'\n".encode()}
        for name, data in tree.items():
            path = self.repo / name
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(data)
        (self.repo / "bin" / "tool").chmod(0o755)
        os.symlink("app.py", self.repo / "link.py")
        self.git("add", "-A")
        self.git("add", "--chmod=+x", "bin/tool")
        self.git("commit", "-qm", "fixture tree")
        base = self.git("rev-parse", "HEAD")
        (self.repo / "docs" / "guide.md").write_text("# Guide\n\nMore.\n")
        self.git("commit", "-qam", "reviewable change")
        head = self.git("rev-parse", "HEAD")
        (self.repo / "app.py").write_text("example = 'dirty'\n")
        (self.repo / "staged.py").write_text("staged = 1\n")
        self.git("add", "staged.py")
        (self.repo / "untracked.py").write_text("untracked = 1\n")

        supplied = {"app.py": ("100644", "extension"), "docs/guide.md": ("100644", "extension"),
                    "edge.py": ("100644", "extension"), "Makefile": ("100644", "name"), "bin/tool": ("100755", "script")}
        omitted = {"private_path": 6, "sensitive_pattern": 1, "not_regular": 1, "unsupported_type": 1, "oversize": 1,
                   "undecodable": 1, "secret_content": 1}
        left_out = set(self.git("ls-tree", "-r", "--name-only", head).splitlines()) - set(supplied)
        self.assertEqual(len(left_out), sum(omitted.values()))
        shared = {}
        for mode, argv, brief in (
                ("architect", ("architect", "--repo", str(self.repo), "--brief", "Plan the storage layer"), None),
                ("repo-review", ("repo-review", "--repo", str(self.repo)), None),
                ("check", ("check", "--repo", str(self.repo), "--base", base, "--head", head, "--brief-stdin"), "{}")):
            with self.subTest(mode):
                p = self.call(*argv, input=brief)
                self.assertEqual(p.returncode, 0, p.stderr)
                if mode == "check":
                    self.assertEqual(json.loads(p.stdout), {"head": head, "model": "gpt-6.2-sol", "findings": [],
                                                            "prior_fixed": []})
                else:
                    self.assertEqual(p.stdout.splitlines()[0], f"GPT-6 Astra · {head} · 5 files available, 12 excluded")
                call = self.received()
                given = {name[len("source/"):]: blob for name, blob in call["blobs"].items() if name.startswith("source/")}
                self.assertEqual(set(given), set(supplied))
                inventory = call["inventory"]
                self.assertIsNotNone(inventory, "no inventory.json beside source/")
                self.assertEqual(inventory["revision"], head)
                entries = {entry["path"]: entry for entry in inventory["files"]}
                self.assertEqual(len(entries), len(inventory["files"]))
                self.assertEqual(set(entries), set(supplied))
                for name, (bits, reason) in supplied.items():
                    committed = self.git("rev-parse", f"{head}:{name}")
                    self.assertEqual(given[name]["oid"], committed, name)
                    self.assertEqual({key: entries[name].get(key) for key in ("path", "mode", "oid", "size", "reason")},
                                     {"path": name, "mode": bits, "oid": committed, "size": given[name]["size"],
                                      "reason": reason})
                self.assertEqual(inventory["bounds"], {"file_bytes": FILE_LIMIT, "tree_bytes": 128 * 1024 * 1024,
                                                       "brief_chars": 64000})
                self.assertEqual({key: n for key, n in inventory["omitted"].items() if n}, omitted)
                for name in left_out:
                    self.assertNotIn(name, call["contents"]["inventory.json"])
                shared[mode] = (inventory["revision"], sorted(inventory["files"], key=lambda e: e["path"]),
                                inventory["bounds"], inventory["omitted"])
        self.assertEqual(list(shared), ["architect", "repo-review", "check"], "a consultation gave no inventory")
        self.assertEqual(shared["architect"], shared["repo-review"])
        self.assertEqual(shared["architect"], shared["check"])

    def test_sensitive_omission_paths_stay_local(self):
        """Omitted paths stay on this machine: a diagnostic under the git common dir names each with its category, while
        Codex's files, their contents, its prompt and harness-gpt's own output carry only counts; credential and
        sensitive-path blobs are never read."""
        settings = self.repo / ".claude" / "settings.json"
        settings.parent.mkdir()
        settings.write_text(json.dumps({"env": {"HARNESS_SENSITIVE_PATHS": "internal"}}))
        unread = {"walrus-credentials.yaml": "walrus: 1\n", "config/pelican.pem": "pelican\n",
                  "internal/orchid-roadmap.md": "# Orchid\n"}
        for name, text in {**unread, "heron.py": f"KEY = '{AWS_KEY}'\n"}.items():
            path = self.repo / name
            path.parent.mkdir(exist_ok=True)
            path.write_text(text)
        self.git("add", "-A")
        self.git("commit", "-qm", "private fixtures")
        head = self.git("rev-parse", "HEAD")
        blobs = {self.git("rev-parse", f"{head}:{name}"): name for name in unread}
        expected = dict.fromkeys((".env", "credentials/example.py", "secrets.yaml", "aws-credentials.toml",
                                  "service-account-prod-us.yaml", ".claude/settings.json", "walrus-credentials.yaml",
                                  "config/pelican.pem"), "private_path")
        expected.update({"internal/orchid-roadmap.md": "sensitive_pattern", "heron.py": "secret_content"})
        env, trace = self.traced_env()
        p = self.call("repo-review", "--repo", str(self.repo), "--brief", "Review storage", env=env)
        self.assertEqual(p.returncode, 0, p.stderr)
        call = self.received()
        seen = [*call["files"], *call["contents"].values(), call["input"], *call["args"], p.stdout, p.stderr]
        for hidden in [*expected, AWS_KEY]:
            self.assertFalse([text for text in seen if hidden in text], hidden)
        commands = [json.loads(line) for line in trace.read_text().splitlines()]
        self.assertTrue(any(head in " ".join(c["argv"]) for c in commands), "the trace saw none of the tool's git calls")
        for command in commands:
            asked = " ".join(command["argv"]) + "\n" + command["stdin"]
            for oid, name in blobs.items():
                self.assertNotIn(oid, asked, f"{name} was read: {command}")
                self.assertFalse(any(arg.endswith(":" + name) for arg in command["argv"]), f"{name} was read: {command}")
        self.assertIsNotNone(call["inventory"], "no inventory.json beside source/")
        self.assertEqual({key: n for key, n in call["inventory"]["omitted"].items() if n}, dict(Counter(expected.values())))
        self.assertEqual(self.local_omissions(head), expected)

    def test_excluded_changed_path_cannot_report_clean(self):
        """A changed path the snapshot excludes, on either side of the patch, stops check with exit 1 before Codex runs,
        even when Sol would answer with no findings; excluded files the patch leaves alone are only counted."""
        (self.root / "reply.json").write_text(SOL_CLEAN)
        main = self.git("rev-parse", "main")

        def add_credential():
            (self.repo / "walrus-credentials.yaml").write_text("walrus: 1\n")

        def delete_credential():
            (self.repo / ".env").unlink()

        def add_symlink():
            os.symlink("app.py", self.repo / "link.py")

        def write_secret():
            (self.repo / "app.py").write_text(f"KEY = '{AWS_KEY}'\n")

        def remove_secret():  # the base holds the secret, so the patch's removed lines would carry it
            write_secret()
            self.git("commit", "-qam", "secret")
            base = self.git("rev-parse", "HEAD")
            (self.repo / "app.py").write_text("example = 2\n")
            return base

        rows = [  # name, the branch's change (it returns its own base, or None for main), text the refusal never shows
            ("credential file added", add_credential, "walrus-credentials.yaml"),
            ("credential file deleted", delete_credential, ".env"),
            ("symlink added", add_symlink, ""),
            ("secret written into source", write_secret, AWS_KEY),
            ("secret removed from source", remove_secret, AWS_KEY),
        ]
        for i, (name, change, hidden) in enumerate(rows):
            with self.subTest(name):
                self.git("switch", "-q", "-f", "-C", f"t/row-{i}", "main")
                self.log.unlink(missing_ok=True)
                base = change() or main
                self.git("add", "-A")
                self.git("commit", "-qm", name)
                argv = ["check", "--repo", str(self.repo), "--base", base, "--head", self.git("rev-parse", "HEAD")]
                p = self.call(*argv) if i == 0 else run_in_process(TOOL, argv, cwd=self.repo, env=self.env)
                self.assertEqual(p.returncode, 1, p.stderr)
                self.assertEqual(p.stdout.strip(), "")
                self.assertFalse(self.log.exists(), "Codex was called")
                if hidden:
                    self.assertNotIn(hidden, p.stderr)

        self.git("switch", "-q", "-f", "-C", "t/gap", "main")
        add_credential()
        add_symlink()
        self.git("add", "-A")
        self.git("commit", "-qm", "excluded files the patch leaves alone")
        base = self.git("rev-parse", "HEAD")
        (self.repo / "app.py").write_text("example = 2\n")
        self.git("commit", "-qam", "reviewable change")
        head = self.git("rev-parse", "HEAD")
        p = run_in_process(TOOL, ["check", "--repo", str(self.repo), "--base", base, "--head", head],
                           cwd=self.repo, env=self.env)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout), {"head": head, "model": "gpt-6.2-sol", "findings": [], "prior_fixed": []})
        call = self.received()
        self.assertIsNotNone(call["inventory"], "no inventory.json beside source/ and changes.diff")
        self.assertEqual([entry["path"] for entry in call["inventory"]["files"]], ["app.py"])
        self.assertEqual({key: n for key, n in call["inventory"]["omitted"].items() if n},
                         {"private_path": 6, "not_regular": 1})
        self.assertNotIn("walrus-credentials.yaml", json.dumps(call) + p.stderr)
