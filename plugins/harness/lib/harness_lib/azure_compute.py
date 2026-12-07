"""Azure CLI backend for harness-compute (#709): Osaka-first quota probe, VM provisioning,
deallocation, teardown and SSH address lookup.

All calls invoke the `az` CLI (overridable with `HARNESS_AZ`) with `shell=False` and
`start_new_session=True`. Subscription IDs, tenant IDs and IPv4 addresses are redacted from
all errors and status records; resource IDs outside the configured resource group are refused.

Standard library only; works with Python 3.9 or newer (no PyYAML).
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import shutil
import subprocess
import tempfile

from harness_lib.cli import Problem
from harness_lib.compute import DEFAULT_LOCATION, vm_spec
from harness_lib.text import first_line

IMAGE = "Canonical:ubuntu-24_04-lts:server:latest"
DATA_DEVICE = "/dev/disk/azure/scsi1/lun0"
AZ_TIMEOUT = 1800
ABSENT_CODES = {"ResourceNotFound", "NotFound", "ResourceGroupNotFound"}
ERROR_CODE_RE = re.compile(r"\(([A-Za-z][A-Za-z0-9]*)\)")
UUID_RE = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")


def az_binary(explicit=None):
    exe = explicit or os.environ.get("HARNESS_AZ") or "az"
    if os.path.sep in exe:
        return exe if os.access(exe, os.X_OK) else None
    return shutil.which(exe)


def redact(text):
    """Strip UUIDs (subscription/tenant IDs) and IPv4 addresses from diagnostic text."""
    cleaned = UUID_RE.sub("<redacted-id>", str(text or ""))
    return IPV4_RE.sub("<redacted-ip>", cleaned)


def build_cloud_init(*, data_mount, remote_user, data_device=DATA_DEVICE):
    """Stdlib-only #cloud-config that mounts the encrypted data disk and installs uv/git/rsync."""
    part = f"{data_device}-part1"
    return (
        "#cloud-config\n"
        "package_update: true\n"
        "packages:\n"
        "  - git\n"
        "  - rsync\n"
        "  - curl\n"
        "  - ca-certificates\n"
        "disk_setup:\n"
        f"  {data_device}:\n"
        "    table_type: gpt\n"
        "    layout: true\n"
        "    overwrite: false\n"
        "fs_setup:\n"
        f"  - device: {data_device}\n"
        "    partition: 1\n"
        "    filesystem: ext4\n"
        "mounts:\n"
        f"  - [{part}, {data_mount}, ext4, 'defaults,nofail', '0', '2']\n"
        "runcmd:\n"
        f"  - mkdir -p {data_mount}/repos {data_mount}/shared\n"
        f"  - chown -R {remote_user}:{remote_user} {data_mount}\n"
        "  - >-\n"
        "    sh -c 'command -v uv >/dev/null 2>&1 || "
        "curl --proto =https --tlsv1.2 -LsSf https://astral.sh/uv/install.sh | "
        "env UV_INSTALL_DIR=/usr/local/bin UV_NO_MODIFY_PATH=1 sh'\n"
    )


def normalize_power_state(raw):
    text = str(raw or "").strip().lower()
    if "running" in text:
        return "running"
    if "deallocated" in text:
        return "deallocated"
    if "deallocating" in text:
        return "deallocating"
    if "starting" in text:
        return "starting"
    if "stopped" in text:
        return "stopped"
    return text or "unknown"


class AzureCompute:
    """Scoped Azure CLI wrapper for one resource group."""

    def __init__(self, resource_group, *, az_bin=None, timeout=AZ_TIMEOUT):
        self.resource_group = resource_group
        self._az_bin = az_bin
        self.timeout = timeout

    def _exe(self):
        exe = az_binary(self._az_bin)
        if not exe:
            raise Problem("az CLI not found on PATH; install with `brew install azure-cli` and run `az login`")
        return exe

    def _run(self, args, *, with_rg=True, absent_ok=False):
        cmd = [self._exe(), *args]
        if with_rg:
            cmd += ["--resource-group", self.resource_group]
        cmd += ["--output", "json", "--only-show-errors"]
        label = "az " + " ".join(a for a in args[:3] if not a.startswith("-"))
        try:
            done = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                stdin=subprocess.DEVNULL,
                timeout=self.timeout,
                start_new_session=True,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise Problem(f"{label} timed out after {self.timeout} s") from None
        except OSError as err:
            raise Problem(f"cannot run {label}: {redact(err.strerror or err)}") from None
        if done.returncode == 0:
            return done.stdout or ""
        stderr = done.stderr or ""
        code = next(iter(ERROR_CODE_RE.findall(stderr)), None)
        if absent_ok and code in ABSENT_CODES:
            return ""
        detail = redact(first_line(stderr))
        if code:
            raise Problem(f"{label} failed ({code}): {detail}")
        raise Problem(f"{label} failed (exit {done.returncode}): {detail or 'no output'}")

    def _json(self, args, *, with_rg=True, absent_ok=False):
        raw = self._run(args, with_rg=with_rg, absent_ok=absent_ok)
        if not raw.strip():
            return None
        try:
            return json.loads(raw)
        except ValueError:
            label = "az " + " ".join(a for a in args[:2] if not a.startswith("-"))
            raise Problem(f"{label} printed invalid JSON") from None

    def validate_resource_id(self, resource_id, kind):
        """Return the resource name if `resource_id` belongs to `self.resource_group` and `kind`."""
        parts = str(resource_id or "").strip("/").split("/")
        if not (
            len(parts) == 8
            and parts[0].lower() == "subscriptions"
            and parts[2].lower() == "resourcegroups"
            and parts[3].lower() == self.resource_group.lower()
            and parts[6].lower() == kind.lower()
        ):
            raise Problem(f"refused: resource ID is outside resource group {self.resource_group} ({kind})")
        return parts[7]

    # --------------------------------------------------------------- quota
    def check_quota(self, location, size, priority="Regular"):
        spec = vm_spec(size)
        needed = spec["vcpus"]
        entries = self._json(["vm", "list-usage", "--location", location], with_rg=False)
        if not isinstance(entries, list):
            raise Problem(f"az vm list-usage for {location} returned no list")

        by_key = {}
        for row in entries:
            if not isinstance(row, dict):
                continue
            name = row.get("name") or {}
            val = str(name.get("value") or "").strip().lower()
            loc_val = str(name.get("localizedValue") or "").strip()
            used = int(row.get("currentValue") or 0)
            limit = int(row.get("limit") or 0)
            info = {"name": name.get("value") or loc_val, "label": loc_val, "used": used, "limit": limit,
                    "free": max(0, limit - used)}
            if val:
                by_key[val] = info
            if loc_val:
                by_key[loc_val.lower()] = info

        regional_key = "lowprioritycores" if priority == "Spot" else "cores"
        regional = by_key.get(regional_key)
        family = by_key.get(spec["family"].lower())
        if family is None:
            # Fallback match on normalized alphanumeric family token.
            want = re.sub(r"[^a-z0-9]", "", spec["family"].lower())
            for k, info in by_key.items():
                if re.sub(r"[^a-z0-9]", "", k) == want:
                    family = info
                    break

        reasons = []
        guidance = []
        reg_free = regional["free"] if regional else 0
        reg_limit = regional["limit"] if regional else 0
        reg_used = regional["used"] if regional else 0
        fam_free = family["free"] if family else None
        fam_limit = family["limit"] if family else None
        fam_used = family["used"] if family else None

        if regional is None:
            reasons.append(f"could not read regional {'low-priority ' if priority == 'Spot' else ''}vCPU quota in {location}")
        elif reg_free < needed:
            kind = "regional low-priority vCPUs" if priority == "Spot" else "regional vCPUs"
            reasons.append(f"need {needed} {kind} in {location}, only {reg_free} free ({reg_used}/{reg_limit})")
            if priority == "Spot":
                guidance.append("Try --priority Regular (Free Trial caps Spot low-priority vCPUs at 3) or upgrade to Pay-As-You-Go.")
            elif needed > reg_limit:
                guidance.append(
                    f"Upgrade Azure Free Trial to Pay-As-You-Go for >{reg_limit} vCPUs, or use Standard_E4as_v5 (4 vCPU / 32 GB RAM)."
                )
            elif location.lower() != DEFAULT_LOCATION:
                guidance.append(f"Try Osaka (--location {DEFAULT_LOCATION}) for a separate regional vCPU quota.")

        if family is not None and fam_free < needed:
            reasons.append(f"family {family['label'] or family['name']} has {fam_free} free ({fam_used}/{fam_limit}), need {needed}")
            if needed > fam_limit:
                guidance.append("Upgrade to Pay-As-You-Go and request a family quota increase, or pick a 4-vCPU size.")

        return {
            "available": len(reasons) == 0,
            "location": location,
            "size": size,
            "priority": priority,
            "required_vcpus": needed,
            "ram_gb": spec["ram_gb"],
            "regional_used": reg_used,
            "regional_limit": reg_limit,
            "regional_free": reg_free,
            "family_name": family["label"] if family else spec["family"],
            "family_used": fam_used,
            "family_limit": fam_limit,
            "family_free": fam_free,
            "reasons": reasons,
            "guidance": guidance,
        }

    # --------------------------------------------------------------- inspect
    def vm_show(self, vm_name):
        data = self._json(["vm", "show", "--name", vm_name, "--show-details"], absent_ok=True)
        return data if isinstance(data, dict) else None

    def status(self, cfg):
        vm = self.vm_show(cfg["vm_name"])
        if vm is None:
            return {
                "exists": False,
                "power_state": "absent",
                "resource_group": self.resource_group,
                "vm_name": cfg["vm_name"],
                "location": cfg["location"],
                "zone": cfg["zone"],
                "size": cfg["size"],
                "priority": cfg["priority"],
                "disk_gb": cfg["disk_gb"],
            }
        hw = vm.get("hardwareProfile") or {}
        zones = vm.get("zones") or []
        return {
            "exists": True,
            "power_state": normalize_power_state(vm.get("powerState")),
            "resource_group": self.resource_group,
            "vm_name": cfg["vm_name"],
            "location": str(vm.get("location") or cfg["location"]),
            "zone": str(zones[0]) if zones else "",
            "size": str(hw.get("vmSize") or cfg["size"]),
            "priority": str(vm.get("priority") or cfg["priority"]),
            "disk_gb": cfg["disk_gb"],
        }

    def address(self, vm_name):
        vm = self.vm_show(vm_name)
        if vm is None:
            raise Problem(f"VM {vm_name} does not exist in resource group {self.resource_group}")
        if normalize_power_state(vm.get("powerState")) != "running":
            raise Problem(f"VM {vm_name} is not running; run `harness-compute up` first")
        raw = str(vm.get("publicIps") or "").split(",")[0].strip()
        try:
            return str(ipaddress.ip_address(raw))
        except ValueError:
            raise Problem(f"VM {vm_name} has no public IP address yet") from None

    # --------------------------------------------------------------- lifecycle
    def ensure_up(self, cfg, *, dry_run=False):
        vm_name = cfg["vm_name"]
        existing = self.vm_show(vm_name)
        if existing is not None:
            state = normalize_power_state(existing.get("powerState"))
            if state == "running":
                return {
                    "action": "already-running",
                    "dry_run": dry_run,
                    "power_state": "running",
                    "location": str(existing.get("location") or cfg["location"]),
                    "zone": str((existing.get("zones") or [""])[0]),
                    "size": str((existing.get("hardwareProfile") or {}).get("vmSize") or cfg["size"]),
                    "priority": str(existing.get("priority") or cfg["priority"]),
                }
            if dry_run:
                return {
                    "action": "start",
                    "dry_run": True,
                    "power_state": state,
                    "location": str(existing.get("location") or cfg["location"]),
                    "zone": str((existing.get("zones") or [""])[0]),
                    "size": str((existing.get("hardwareProfile") or {}).get("vmSize") or cfg["size"]),
                    "priority": str(existing.get("priority") or cfg["priority"]),
                }
            self._run(["vm", "start", "--name", vm_name])
            return {
                "action": "started",
                "dry_run": False,
                "power_state": "running",
                "location": str(existing.get("location") or cfg["location"]),
                "zone": str((existing.get("zones") or [""])[0]),
                "size": str((existing.get("hardwareProfile") or {}).get("vmSize") or cfg["size"]),
                "priority": str(existing.get("priority") or cfg["priority"]),
            }

        quota = self.check_quota(cfg["location"], cfg["size"], cfg["priority"])
        if not quota["available"]:
            hint = " ".join(quota["guidance"])
            reason = "; ".join(quota["reasons"])
            raise Problem(f"insufficient Azure quota in {cfg['location']} for {cfg['size']}: {reason}"
                          + (f". {hint}" if hint else ""))

        pub_key = cfg["ssh_key"] + ".pub"
        if not os.path.isfile(pub_key):
            raise Problem(f"SSH public key not found at {pub_key}; set HARNESS_COMPUTE_SSH_KEY or create a key")

        if dry_run:
            return {
                "action": "create",
                "dry_run": True,
                "power_state": "absent",
                "location": cfg["location"],
                "zone": cfg["zone"],
                "size": cfg["size"],
                "priority": cfg["priority"],
                "disk_gb": cfg["disk_gb"],
                "quota": quota,
            }

        self._run(["group", "create", "--name", self.resource_group, "--location", cfg["location"]], with_rg=False)

        data_disk_name = f"{vm_name}-data"
        existing_disk = self._json(["disk", "show", "--name", data_disk_name], absent_ok=True)
        if isinstance(existing_disk, dict) and isinstance(existing_disk.get("id"), str):
            disk_id = existing_disk["id"]
            self.validate_resource_id(disk_id, "disks")
        else:
            disk_args = [
                "disk", "create", "--name", data_disk_name,
                "--location", cfg["location"],
                "--size-gb", str(cfg["disk_gb"]),
                "--sku", cfg["disk_sku"],
                "--encryption-type", "EncryptionAtRestWithPlatformKey",
                "--tags", "harness-compute=shared",
            ]
            if cfg["zone"]:
                disk_args += ["--zone", cfg["zone"]]
            made_disk = self._json(disk_args)
            if not isinstance(made_disk, dict) or not isinstance(made_disk.get("id"), str):
                raise Problem("az disk create returned no disk id")
            disk_id = made_disk["id"]
            self.validate_resource_id(disk_id, "disks")

        cloud_init = build_cloud_init(data_mount=cfg["data_mount"], remote_user=cfg["remote_user"])
        with tempfile.TemporaryDirectory(prefix="harness-az-") as tmp:
            ci_path = os.path.join(tmp, "cloud-init.yaml")
            with open(ci_path, "w", encoding="utf-8") as fh:
                fh.write(cloud_init)
            vm_args = [
                "vm", "create", "--name", vm_name,
                "--location", cfg["location"],
                "--size", cfg["size"],
                "--image", IMAGE,
                "--admin-username", cfg["remote_user"],
                "--authentication-type", "ssh",
                "--ssh-key-values", pub_key,
                "--custom-data", ci_path,
                "--storage-sku", cfg["disk_sku"],
                "--attach-data-disks", disk_id,
                "--data-disk-delete-option", "Detach",
                "--os-disk-name", f"{vm_name}-os",
                "--os-disk-delete-option", "Delete",
                "--nic-delete-option", "Delete",
                "--public-ip-sku", "Standard",
                "--public-ip-address", f"{vm_name}-ip",
                "--nsg", f"{vm_name}-nsg",
                "--nsg-rule", "SSH",
                "--vnet-name", f"{vm_name}-vnet",
                "--subnet", "default",
                "--tags", "harness-compute=shared",
            ]
            if cfg["zone"]:
                vm_args += ["--zone", cfg["zone"]]
            if cfg["priority"] == "Spot":
                vm_args += ["--priority", "Spot", "--eviction-policy", "Deallocate", "--max-price", "-1"]
            try:
                made_vm = self._json(vm_args)
            except BaseException:
                self._cleanup_network(vm_name)
                raise

        if not isinstance(made_vm, dict) or not isinstance(made_vm.get("id"), str):
            raise Problem("az vm create returned no VM id")
        self.validate_resource_id(made_vm["id"], "virtualMachines")

        if cfg["autoshutdown_utc"]:
            self._run(["vm", "auto-shutdown", "--name", vm_name, "--time", cfg["autoshutdown_utc"]])

        return {
            "action": "created",
            "dry_run": False,
            "power_state": "running",
            "location": cfg["location"],
            "zone": cfg["zone"],
            "size": cfg["size"],
            "priority": cfg["priority"],
            "disk_gb": cfg["disk_gb"],
            "autoshutdown_utc": cfg["autoshutdown_utc"],
        }

    def deallocate(self, cfg, *, dry_run=False):
        vm_name = cfg["vm_name"]
        existing = self.vm_show(vm_name)
        if existing is None:
            return {"action": "absent", "dry_run": dry_run, "power_state": "absent"}
        state = normalize_power_state(existing.get("powerState"))
        if state == "deallocated":
            return {"action": "already-deallocated", "dry_run": dry_run, "power_state": "deallocated"}
        if dry_run:
            return {"action": "deallocate", "dry_run": True, "power_state": state}
        self._run(["vm", "deallocate", "--name", vm_name])
        return {"action": "deallocated", "dry_run": False, "power_state": "deallocated"}

    def destroy(self, cfg, *, dry_run=False):
        vm_name = cfg["vm_name"]
        existing = self.vm_show(vm_name)
        if existing is not None and isinstance(existing.get("id"), str):
            self.validate_resource_id(existing["id"], "virtualMachines")
        if dry_run:
            return {"action": "destroy", "dry_run": True, "exists": existing is not None}

        if existing is not None:
            self._run(["vm", "delete", "--name", vm_name, "--yes"], absent_ok=True)
        failed = self._cleanup_network(vm_name)
        for disk_name in (f"{vm_name}-os", f"{vm_name}-data"):
            try:
                self._run(["disk", "delete", "--name", disk_name, "--yes"], absent_ok=True)
            except Problem:
                failed += 1
        if failed:
            raise Problem(f"VM deleted, but {failed} associated resource(s) failed to delete")
        return {"action": "destroyed", "dry_run": False, "power_state": "absent"}

    def _cleanup_network(self, vm_name):
        failed = 0
        for kind, name in (
            ("nic", f"{vm_name}VMNic"),
            ("public-ip", f"{vm_name}-ip"),
            ("nsg", f"{vm_name}-nsg"),
            ("vnet", f"{vm_name}-vnet"),
        ):
            try:
                self._run(["network", kind, "delete", "--name", name], absent_ok=True)
            except Problem:
                failed += 1
        return failed
