"""Cross-CLI MCP connector manifest and sync tool tests (#757)."""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

from work_support import PLUGIN_DIR, WorkTest, setUpModule, tearDownModule, write

__all__ = ["setUpModule", "tearDownModule"]

TOOL = PLUGIN_DIR / "bin" / "harness-mcp"
SECRET_VALUE = "synthetic-mcp-secret-token-757"


class McpSyncTest(WorkTest):
    def setUp(self):
        super().setUp()
        self.manifest = Path(self.home, ".claude", "harness", "mcp.json")
        self.claude_cfg = Path(self.home, ".claude.json")
        self.codex_cfg = Path(self.home, ".codex", "config.toml")
        self.gemini_cfg = Path(self.home, ".gemini", "config", "mcp_config.json")

    def run_mcp(self, *args, **extra):
        res = subprocess.run(
            [sys.executable, str(TOOL), *args],
            cwd=self.repo,
            env=self.env(**extra),
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertNotIn("Traceback", res.stderr)
        self.assertNotIn(SECRET_VALUE, res.stdout + res.stderr)
        return res

    def sample_manifest(self):
        return {
            "servers": {
                "playwright": {
                    "transport": "stdio",
                    "command": "npx",
                    "args": ["-y", "@playwright/mcp@latest"],
                    "env": {},
                },
                "salesforce": {
                    "transport": "stdio",
                    "command": "npx",
                    "args": ["-y", "@salesforce/mcp"],
                    "env": {"SF_ACCESS_TOKEN": SECRET_VALUE},
                },
                "jotform": {
                    "transport": "http",
                    "url": "https://mcp.jotform.com/mcp",
                    "headers": {"Authorization": f"Bearer {SECRET_VALUE}"},
                },
                "google-workspace": {
                    "transport": "stdio",
                    "command": "npx",
                    "args": ["-y", "@googleworkspace/mcp"],
                    "env": {},
                },
            }
        }

    def test_init_creates_template_manifest_without_overwriting(self):
        res = self.run_mcp("init", "--json")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        data = json.loads(res.stdout)
        self.assertEqual(data["status"], "created")
        self.assertTrue(self.manifest.is_file())
        mode = stat.S_IMODE(self.manifest.stat().st_mode)
        self.assertEqual(mode, 0o600)
        loaded = json.loads(self.manifest.read_text(encoding="utf-8"))
        for expected in ("playwright", "salesforce", "jotform", "google-workspace"):
            self.assertIn(expected, loaded["servers"])

        # Calling init again never overwrites an existing manifest.
        self.manifest.write_text(json.dumps({"servers": {"custom": {"transport": "stdio", "command": "echo"}}}),
                                 encoding="utf-8")
        again = self.run_mcp("init", "--json")
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertEqual(json.loads(again.stdout)["status"], "exists")
        self.assertIn("custom", json.loads(self.manifest.read_text(encoding="utf-8"))["servers"])

    def test_sync_renders_all_three_clis_preserves_unrelated_settings_and_is_idempotent(self):
        write(self.manifest, json.dumps(self.sample_manifest()))
        write(self.claude_cfg, json.dumps({
            "theme": "dark",
            "mcpServers": {"keep-me": {"command": "keep"}},
            "projects": {"/demo": {"mcpServers": {"proj-only": {"command": "p"}}}},
        }))
        write(self.codex_cfg, 'model = "gpt-6.2-sol"\n\n[projects."/demo"]\ntrust_level = "trusted"\n')
        # Mirror macOS agy's real initial 0-byte mcp_config.json.
        write(self.gemini_cfg, "")

        # Dry-run modifies nothing.
        dry = self.run_mcp("sync", "--dry-run", "--json")
        self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
        dry_data = json.loads(dry.stdout)
        self.assertTrue(dry_data["dry_run"])
        self.assertEqual(self.gemini_cfg.read_text(encoding="utf-8"), "")

        # Real sync updates all three targets and creates backups.
        res = self.run_mcp("sync", "--json")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        synced = json.loads(res.stdout)
        for cli in ("claude", "codex", "gemini"):
            self.assertEqual(synced["targets"][cli]["status"], "updated", synced)

        claude_out = json.loads(self.claude_cfg.read_text(encoding="utf-8"))
        self.assertEqual(claude_out["theme"], "dark")
        self.assertIn("keep-me", claude_out["mcpServers"])
        self.assertEqual(claude_out["mcpServers"]["playwright"]["command"], "npx")
        self.assertEqual(claude_out["mcpServers"]["jotform"]["url"], "https://mcp.jotform.com/mcp")
        self.assertIn("proj-only", claude_out["projects"]["/demo"]["mcpServers"])

        codex_out = self.codex_cfg.read_text(encoding="utf-8")
        self.assertIn('model = "gpt-6.2-sol"', codex_out)
        self.assertIn("[mcp_servers.playwright]", codex_out)
        self.assertIn("[mcp_servers.salesforce.env]", codex_out)
        self.assertIn("[mcp_servers.jotform]", codex_out)
        self.assertIn("[mcp_servers.google-workspace]", codex_out)

        gemini_out = json.loads(self.gemini_cfg.read_text(encoding="utf-8"))
        self.assertEqual(gemini_out["mcpServers"]["playwright"]["command"], "npx")
        self.assertEqual(gemini_out["mcpServers"]["jotform"]["url"], "https://mcp.jotform.com/mcp")
        self.assertEqual(gemini_out["mcpServers"]["google-workspace"]["command"], "npx")

        # Status reports all 3 in sync without leaking secret values.
        status = self.run_mcp("status", "--json")
        self.assertEqual(status.returncode, 0, status.stdout + status.stderr)
        st = json.loads(status.stdout)
        for cli in ("claude", "codex", "gemini"):
            self.assertTrue(st["targets"][cli]["in_sync"], st)

        # Second sync is a no-op and adds no extra backup files.
        backups_before = sorted(p.name for p in self.codex_cfg.parent.glob("config.toml.bak-*"))
        self.assertEqual(len(backups_before), 1)
        second = self.run_mcp("sync", "--json")
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        for cli in ("claude", "codex", "gemini"):
            self.assertEqual(json.loads(second.stdout)["targets"][cli]["status"], "unchanged")
        backups_after = sorted(p.name for p in self.codex_cfg.parent.glob("config.toml.bak-*"))
        self.assertEqual(backups_after, backups_before)

    def test_status_detects_drift_and_invalid_manifest_fails_cleanly(self):
        write(self.manifest, json.dumps(self.sample_manifest()))
        self.assertEqual(self.run_mcp("sync", "--json").returncode, 0)

        # Drift Gemini's mcp_config.json by removing one server.
        gemini_data = json.loads(self.gemini_cfg.read_text(encoding="utf-8"))
        del gemini_data["mcpServers"]["jotform"]
        write(self.gemini_cfg, json.dumps(gemini_data))

        status = self.run_mcp("status", "--json")
        self.assertEqual(status.returncode, 0, status.stdout + status.stderr)
        st = json.loads(status.stdout)
        self.assertTrue(st["targets"]["claude"]["in_sync"])
        self.assertTrue(st["targets"]["codex"]["in_sync"])
        self.assertFalse(st["targets"]["gemini"]["in_sync"])
        self.assertIn("jotform", st["targets"]["gemini"]["missing"])

        # Corrupt manifest exits 1 with a single-line error.
        write(self.manifest, "{corrupt")
        bad = self.run_mcp("sync")
        self.assertEqual(bad.returncode, 1)
        self.assertEqual(len(bad.stderr.strip().splitlines()), 1)

        # Help exits 0 for canary.
        help_res = self.run_mcp("--help")
        self.assertEqual(help_res.returncode, 0, help_res.stderr)
        self.assertIn("sync", help_res.stdout)
        self.assertEqual(os.path.exists(self.tmp), True)
