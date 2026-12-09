"""Offline tests for harness-compute core, Osaka quota probe and Azure VM lifecycle (#709)."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True

from compute_support import (  # noqa: E402
    FAKE_IP,
    OSAKA_USAGE_DEFAULT,
    SUB_ID,
    TENANT_ID,
    TOOL,
    make_env,
    read_jsonl,
    run_compute,
)
from gitrepo_support import run_in_process  # noqa: E402


class TestComputeCore(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="harness-compute-test-")
        self.addCleanup(self.tmp.cleanup)
        self.env = make_env(self.tmp.name)

    def test_osaka_quota_passes_for_default_e4as_v5_and_flags_e8as_v5_and_spot(self):
        res = run_compute(["quota", "--json"], self.env)
        self.assertEqual(res.returncode, 0, res.stderr)
        data = json.loads(res.stdout)
        self.assertTrue(data["available"])
        self.assertEqual(data["location"], "japanwest")
        self.assertEqual(data["size"], "Standard_E4as_v5")
        self.assertEqual(data["required_vcpus"], 4)
        self.assertEqual(data["regional_free"], 4)
        self.assertEqual(data["family_free"], 4)

        # 8 vCPUs exceeds the 4-vCPU Free Trial cap in Osaka: must report unavailable with upgrade hint.
        res8 = run_compute(["quota", "--size", "Standard_E8as_v5", "--json"], self.env)
        self.assertEqual(res8.returncode, 0, res8.stderr)
        d8 = json.loads(res8.stdout)
        self.assertFalse(d8["available"])
        self.assertEqual(d8["required_vcpus"], 8)
        self.assertTrue(any("Pay-As-You-Go" in g or "Standard_E4as_v5" in g for g in d8["guidance"]))

        # Spot uses low-priority vCPUs (0/3 in Osaka Free Trial), so 4 vCPU Spot must be flagged unavailable.
        res_spot = run_compute(["quota", "--priority", "Spot", "--json"], self.env)
        self.assertEqual(res_spot.returncode, 0, res_spot.stderr)
        ds = json.loads(res_spot.stdout)
        self.assertFalse(ds["available"])
        self.assertEqual(ds["priority"], "Spot")
        self.assertEqual(ds["regional_free"], 3)

    def test_priority_is_normalized_case_insensitively_and_other_values_are_refused(self):
        spot = run_compute(["quota", "--priority", "sPOT", "--json"], self.env)
        self.assertEqual(spot.returncode, 0, spot.stderr)
        self.assertEqual(json.loads(spot.stdout)["priority"], "Spot")

        args = ["quota", "--priority", "REGULAR", "--json"]
        regular = run_in_process(TOOL, args, cwd=tempfile.gettempdir(), env=self.env)
        self.assertEqual(regular.returncode, 0, regular.stderr)
        self.assertEqual(json.loads(regular.stdout)["priority"], "Regular")

        args = ["quota", "--priority", "Low", "--json"]
        other = run_in_process(TOOL, args, cwd=tempfile.gettempdir(), env=self.env)
        self.assertNotEqual(other.returncode, 0)
        self.assertIn("must be Regular or Spot", other.stderr)

    def test_full_lifecycle_up_status_down_restart_destroy(self):
        # 1. Dry run touches nothing.
        dry = run_compute(["up", "--dry-run", "--json"], self.env)
        self.assertEqual(dry.returncode, 0, dry.stderr)
        dry_data = json.loads(dry.stdout)
        self.assertTrue(dry_data["dry_run"])
        self.assertEqual(dry_data["action"], "create")
        az_log = read_jsonl(self.env["FAKEAZ_LOG"])
        self.assertFalse(any(entry["argv"][:2] in (["vm", "create"], ["disk", "create"]) for entry in az_log))

        # 2. Fresh provision in Osaka Zone 3 with encrypted data disk, cloud-init /data mount and auto-shutdown.
        up = run_compute(["up", "--json"], self.env)
        self.assertEqual(up.returncode, 0, up.stderr)
        up_data = json.loads(up.stdout)
        self.assertEqual(up_data["action"], "created")
        self.assertEqual(up_data["power_state"], "running")
        self.assertEqual(up_data["location"], "japanwest")
        self.assertEqual(up_data["zone"], "3")
        self.assertEqual(up_data["size"], "Standard_E4as_v5")
        self.assertNotIn(FAKE_IP, up.stdout)
        self.assertNotIn(SUB_ID, up.stdout)

        with open(self.env["FAKEAZ_STATE"], encoding="utf-8") as fh:
            az_state = json.load(fh)
        self.assertIn("harness-compute", az_state["groups"])
        vm = az_state["vms"]["harness-compute/harness-compute"]
        self.assertEqual(vm["zones"], ["3"])
        self.assertEqual(vm["hardwareProfile"]["vmSize"], "Standard_E4as_v5")
        self.assertIn("#cloud-config", vm["cloudInit"])
        self.assertIn("/data", vm["cloudInit"])
        self.assertIn("uv", vm["cloudInit"])
        disk = az_state["disks"]["harness-compute/harness-compute-data"]
        self.assertEqual(disk["sku"]["name"], "StandardSSD_LRS")
        self.assertEqual(disk["encryption"]["type"], "EncryptionAtRestWithPlatformKey")
        self.assertIn("harness-compute/harness-compute", az_state["autoshutdown"])

        # 3. Status reports running without leaking raw IP or subscription ID.
        st = run_compute(["status", "--json"], self.env)
        self.assertEqual(st.returncode, 0, st.stderr)
        st_data = json.loads(st.stdout)
        self.assertEqual(st_data["power_state"], "running")
        self.assertEqual(st_data["location"], "japanwest")
        self.assertNotIn(FAKE_IP, st.stdout)
        self.assertNotIn(SUB_ID, st.stdout)

        # 4. SSH uses the VM address as an argv target and passes through remote commands.
        sh = run_compute(["ssh", "--", "uname", "-a"], self.env)
        self.assertEqual(sh.returncode, 0, sh.stderr)
        ssh_calls = read_jsonl(self.env["FAKESSH_LOG"])
        self.assertEqual(len(ssh_calls), 1)
        self.assertIn(f"harness@{FAKE_IP}", ssh_calls[0]["argv"])
        self.assertEqual(ssh_calls[0]["argv"][-2:], ["uname", "-a"])

        # 5. Down deallocates VM but keeps data disk and VM definition intact.
        down = run_compute(["down", "--json"], self.env)
        self.assertEqual(down.returncode, 0, down.stderr)
        down_data = json.loads(down.stdout)
        self.assertEqual(down_data["action"], "deallocated")
        self.assertEqual(down_data["power_state"], "deallocated")
        with open(self.env["FAKEAZ_STATE"], encoding="utf-8") as fh:
            az_state = json.load(fh)
        self.assertIn("harness-compute/harness-compute", az_state["vms"])
        self.assertIn("harness-compute/harness-compute-data", az_state["disks"])

        # 6. Second `up` restarts the existing VM via `az vm start` without recreating disks.
        before_calls = len(read_jsonl(self.env["FAKEAZ_LOG"]))
        up2 = run_compute(["up", "--json"], self.env)
        self.assertEqual(up2.returncode, 0, up2.stderr)
        up2_data = json.loads(up2.stdout)
        self.assertEqual(up2_data["action"], "started")
        self.assertEqual(up2_data["power_state"], "running")
        new_calls = read_jsonl(self.env["FAKEAZ_LOG"])[before_calls:]
        self.assertTrue(any(c["argv"][:2] == ["vm", "start"] for c in new_calls))
        self.assertFalse(any(c["argv"][:2] == ["disk", "create"] for c in new_calls))
        self.assertFalse(any(c["argv"][:2] == ["vm", "create"] for c in new_calls))

        # 7. Destroy requires --yes; with --yes it deletes VM, NIC, IP, NSG, VNet, OS disk and data disk.
        refused = run_compute(["destroy"], self.env)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("--yes", refused.stderr)

        destroyed = run_compute(["destroy", "--yes", "--json"], self.env)
        self.assertEqual(destroyed.returncode, 0, destroyed.stderr)
        d_data = json.loads(destroyed.stdout)
        self.assertEqual(d_data["action"], "destroyed")
        with open(self.env["FAKEAZ_STATE"], encoding="utf-8") as fh:
            az_state = json.load(fh)
        self.assertEqual(az_state["vms"], {})
        self.assertEqual(az_state["disks"], {})
        self.assertEqual(az_state["nics"], {})
        self.assertEqual(az_state["ips"], {})
        self.assertEqual(az_state["nsgs"], {})
        self.assertEqual(az_state["vnets"], {})

    def test_up_refuses_when_quota_insufficient(self):
        env = dict(self.env, HARNESS_COMPUTE_SIZE="Standard_E8as_v5")
        res = run_compute(["up", "--json"], env)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("quota", res.stderr.lower())
        az_log = read_jsonl(self.env["FAKEAZ_LOG"])
        self.assertFalse(any(c["argv"][:2] == ["vm", "create"] for c in az_log))

    def test_error_redacts_subscription_tenant_and_ip_and_refuses_foreign_rg(self):
        with open(self.env["FAKEAZ_STATE"], encoding="utf-8") as fh:
            st = json.load(fh)
        st["fail"]["vm list-usage"] = (
            f"(QuotaExceeded) Subscription {SUB_ID} tenant {TENANT_ID} host {FAKE_IP} failed"
        )
        with open(self.env["FAKEAZ_STATE"], "w", encoding="utf-8") as fh:
            json.dump(st, fh)

        res = run_compute(["quota"], self.env)
        self.assertNotEqual(res.returncode, 0)
        self.assertNotIn(SUB_ID, res.stderr)
        self.assertNotIn(TENANT_ID, res.stderr)
        self.assertNotIn(FAKE_IP, res.stderr)
        self.assertIn("QuotaExceeded", res.stderr)

        # Direct unit check: AzureCompute refuses resource IDs outside its resource group.
        lib_path = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, "lib"))
        if lib_path not in sys.path:
            sys.path.insert(0, lib_path)
        from harness_lib.azure_compute import AzureCompute
        from harness_lib.cli import Problem

        az = AzureCompute(resource_group="harness-compute", az_bin=self.env["HARNESS_AZ"])
        foreign = f"/subscriptions/{SUB_ID}/resourceGroups/horsetrack/providers/Microsoft.Compute/virtualMachines/logger"
        with self.assertRaises(Problem):
            az.validate_resource_id(foreign, "virtualMachines")

    def test_settings_env_and_cli_override_precedence(self):
        settings_dir = os.path.join(self.env["HOME"], ".claude")
        os.makedirs(settings_dir, exist_ok=True)
        with open(os.path.join(settings_dir, "settings.json"), "w", encoding="utf-8") as fh:
            json.dump({
                "env": {
                    "HARNESS_COMPUTE_LOCATION": "japaneast",
                    "HARNESS_COMPUTE_SIZE": "Standard_D4as_v5",
                    "HARNESS_COMPUTE_ZONE": "",
                }
            }, fh)
        with open(self.env["FAKEAZ_STATE"], encoding="utf-8") as fh:
            st = json.load(fh)
        st["usage"]["japaneast"] = OSAKA_USAGE_DEFAULT
        with open(self.env["FAKEAZ_STATE"], "w", encoding="utf-8") as fh:
            json.dump(st, fh)

        res = run_compute(["quota", "--json"], self.env)
        self.assertEqual(res.returncode, 0, res.stderr)
        data = json.loads(res.stdout)
        self.assertEqual(data["location"], "japaneast")
        self.assertEqual(data["size"], "Standard_D4as_v5")

        # CLI flags override settings file.
        res2 = run_compute(["quota", "--location", "japanwest", "--size", "Standard_E4as_v5", "--json"], self.env)
        self.assertEqual(res2.returncode, 0, res2.stderr)
        data2 = json.loads(res2.stdout)
        self.assertEqual(data2["location"], "japanwest")
        self.assertEqual(data2["size"], "Standard_E4as_v5")

    def test_ssh_key_falls_back_to_sole_non_default_key_when_id_ed25519_absent(self):
        ssh_dir = os.path.join(self.env["HOME"], ".ssh")
        os.unlink(os.path.join(ssh_dir, "id_ed25519"))
        os.unlink(os.path.join(ssh_dir, "id_ed25519.pub"))
        alt = os.path.join(ssh_dir, "horsetrack_oci")
        with open(alt, "w", encoding="utf-8") as fh:
            fh.write("PRIVATE-ALT-KEY\n")
        with open(alt + ".pub", "w", encoding="utf-8") as fh:
            fh.write("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAltKeyTest harness@test\n")

        env = dict(self.env)
        env.pop("HARNESS_COMPUTE_SSH_KEY", None)
        up = run_compute(["up", "--json"], env)
        self.assertEqual(up.returncode, 0, up.stderr)
        sh = run_compute(["ssh", "--", "true"], env)
        self.assertEqual(sh.returncode, 0, sh.stderr)
        ssh_calls = read_jsonl(env["FAKESSH_LOG"])
        self.assertIn(alt, ssh_calls[-1]["argv"])


if __name__ == "__main__":
    unittest.main()
