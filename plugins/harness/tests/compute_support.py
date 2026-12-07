"""Shared offline test fixtures for harness-compute: stateful fake `az`, `ssh`, `rsync` and
`terminal-notifier` executables. Not collected by unittest (named *_support.py).
"""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN = os.path.dirname(HERE)
BIN = os.path.join(PLUGIN, "bin")
TOOL = os.path.join(BIN, "harness-compute")
STANDUP = os.path.join(BIN, "harness-standup")
DIGEST = os.path.join(BIN, "harness-digest")

SUB_ID = "11111111-2222-3333-4444-555555555555"
TENANT_ID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
FAKE_IP = "203.0.113.42"

OSAKA_USAGE_DEFAULT = [
    {"name": {"value": "cores", "localizedValue": "Total Regional vCPUs"}, "currentValue": 0, "limit": 4},
    {"name": {"value": "lowPriorityCores", "localizedValue": "Total Regional Low-priority vCPUs"}, "currentValue": 0, "limit": 3},
    {"name": {"value": "standardEASv5Family", "localizedValue": "Standard EASv5 Family vCPUs"}, "currentValue": 0, "limit": 4},
    {"name": {"value": "standardESv5Family", "localizedValue": "Standard ESv5 Family vCPUs"}, "currentValue": 0, "limit": 4},
    {"name": {"value": "standardDASv5Family", "localizedValue": "Standard DASv5 Family vCPUs"}, "currentValue": 0, "limit": 4},
    {"name": {"value": "standardDSv5Family", "localizedValue": "Standard DSv5 Family vCPUs"}, "currentValue": 0, "limit": 4},
    {"name": {"value": "standardEav6Family", "localizedValue": "standard Eav6 Family vCPUs"}, "currentValue": 0, "limit": 4},
    {"name": {"value": "standardEasv7Family", "localizedValue": "Standard Easv7 Family vCPUs"}, "currentValue": 0, "limit": 4},
]

FAKE_AZ = r'''
import json, os, sys

STATE_PATH = os.environ["FAKEAZ_STATE"]
LOG_PATH = os.environ["FAKEAZ_LOG"]
SUB_ID = "11111111-2222-3333-4444-555555555555"
FAKE_IP = "203.0.113.42"


def load():
    try:
        with open(STATE_PATH, encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return {
            "groups": {},
            "disks": {},
            "vms": {},
            "nics": {},
            "ips": {},
            "nsgs": {},
            "vnets": {},
            "autoshutdown": {},
            "usage": {},
            "fail": {},
        }


def save(state):
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=2)
    os.replace(tmp, STATE_PATH)


def log_call(argv):
    with open(LOG_PATH, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"argv": argv}) + "\n")


def flag(args, *names, default=None):
    for i, tok in enumerate(args):
        if tok in names and i + 1 < len(args):
            return args[i + 1]
    return default


def flags_after(args, name):
    out = []
    if name not in args:
        return out
    i = args.index(name) + 1
    while i < len(args) and not args[i].startswith("--"):
        out.append(args[i])
        i += 1
    return out


def die(msg, code=1):
    sys.stderr.write(msg + "\n")
    sys.exit(code)


def main():
    argv = sys.argv[1:]
    log_call(argv)
    state = load()
    cmd = " ".join(a for a in argv[:3] if not a.startswith("-"))
    for key, err in list(state.get("fail", {}).items()):
        if cmd.startswith(key):
            die(err)

    if argv[:2] == ["vm", "list-usage"]:
        loc = flag(argv, "--location", "-l") or "japanwest"
        usage = state.get("usage", {}).get(loc)
        if usage is None:
            die(f"(LocationNotFound) Unknown location {loc}")
        print(json.dumps(usage))
        return

    if argv[:2] == ["group", "create"]:
        name = flag(argv, "--name", "-n")
        loc = flag(argv, "--location", "-l")
        state["groups"][name] = {"name": name, "location": loc, "id": f"/subscriptions/{SUB_ID}/resourceGroups/{name}"}
        save(state)
        print(json.dumps(state["groups"][name]))
        return

    if argv[:2] == ["group", "show"]:
        name = flag(argv, "--name", "-n")
        if name not in state["groups"]:
            die(f"(ResourceGroupNotFound) Resource group '{name}' could not be found.", 3)
        print(json.dumps(state["groups"][name]))
        return

    if argv[:2] == ["disk", "create"]:
        rg = flag(argv, "--resource-group", "-g")
        name = flag(argv, "--name", "-n")
        loc = flag(argv, "--location", "-l")
        zone = flag(argv, "--zone")
        size_gb = int(flag(argv, "--size-gb") or "128")
        sku = flag(argv, "--sku") or "StandardSSD_LRS"
        enc = flag(argv, "--encryption-type") or ""
        tags = dict(t.split("=", 1) for t in flags_after(argv, "--tags") if "=" in t)
        rid = f"/subscriptions/{SUB_ID}/resourceGroups/{rg}/providers/Microsoft.Compute/disks/{name}"
        disk = {"id": rid, "name": name, "rg": rg, "location": loc, "zone": zone, "diskSizeGb": size_gb,
                "sku": {"name": sku}, "encryption": {"type": enc}, "tags": tags}
        state["disks"][f"{rg}/{name}"] = disk
        save(state)
        print(json.dumps(disk))
        return

    if argv[:2] == ["disk", "show"]:
        rg = flag(argv, "--resource-group", "-g")
        name = flag(argv, "--name", "-n")
        key = f"{rg}/{name}"
        if key not in state["disks"]:
            die(f"(ResourceNotFound) Disk {name} not found", 3)
        print(json.dumps(state["disks"][key]))
        return

    if argv[:2] == ["disk", "delete"]:
        rg = flag(argv, "--resource-group", "-g")
        name = flag(argv, "--name", "-n")
        key = f"{rg}/{name}"
        if key not in state["disks"]:
            die(f"(ResourceNotFound) Disk {name} not found", 3)
        del state["disks"][key]
        save(state)
        print("{}")
        return

    if argv[:2] == ["vm", "create"]:
        rg = flag(argv, "--resource-group", "-g")
        name = flag(argv, "--name", "-n")
        loc = flag(argv, "--location", "-l")
        zone = flag(argv, "--zone")
        size = flag(argv, "--size")
        image = flag(argv, "--image")
        user = flag(argv, "--admin-username")
        priority = flag(argv, "--priority") or "Regular"
        eviction = flag(argv, "--eviction-policy")
        custom_path = flag(argv, "--custom-data")
        cloud_init = ""
        if custom_path and os.path.isfile(custom_path):
            with open(custom_path, encoding="utf-8") as fh:
                cloud_init = fh.read()
        data_disk = flag(argv, "--attach-data-disks")
        os_disk = flag(argv, "--os-disk-name") or f"{name}-os"
        pub_ip = flag(argv, "--public-ip-address") or f"{name}-ip"
        nsg = flag(argv, "--nsg") or f"{name}-nsg"
        vnet = flag(argv, "--vnet-name") or f"{name}-vnet"
        tags = dict(t.split("=", 1) for t in flags_after(argv, "--tags") if "=" in t)
        rid = f"/subscriptions/{SUB_ID}/resourceGroups/{rg}/providers/Microsoft.Compute/virtualMachines/{name}"
        vm = {
            "id": rid,
            "name": name,
            "rg": rg,
            "location": loc,
            "zones": [zone] if zone else [],
            "hardwareProfile": {"vmSize": size},
            "image": image,
            "adminUsername": user,
            "priority": priority,
            "evictionPolicy": eviction,
            "powerState": "VM running",
            "publicIps": FAKE_IP,
            "cloudInit": cloud_init,
            "tags": tags,
            "storageProfile": {
                "osDisk": {"name": os_disk},
                "dataDisks": [{"managedDisk": {"id": data_disk}}] if data_disk else [],
            },
        }
        state["vms"][f"{rg}/{name}"] = vm
        state["disks"][f"{rg}/{os_disk}"] = {
            "id": f"/subscriptions/{SUB_ID}/resourceGroups/{rg}/providers/Microsoft.Compute/disks/{os_disk}",
            "name": os_disk, "rg": rg,
        }
        state["nics"][f"{rg}/{name}VMNic"] = {"name": f"{name}VMNic", "rg": rg}
        state["ips"][f"{rg}/{pub_ip}"] = {"name": pub_ip, "rg": rg, "ipAddress": FAKE_IP}
        state["nsgs"][f"{rg}/{nsg}"] = {"name": nsg, "rg": rg}
        state["vnets"][f"{rg}/{vnet}"] = {"name": vnet, "rg": rg}
        save(state)
        print(json.dumps({"id": rid, "publicIpAddress": FAKE_IP, "powerState": "VM running", "location": loc}))
        return

    if argv[:2] == ["vm", "show"]:
        rg = flag(argv, "--resource-group", "-g")
        name = flag(argv, "--name", "-n")
        key = f"{rg}/{name}"
        if key not in state["vms"]:
            die(f"(ResourceNotFound) VM {name} in /subscriptions/{SUB_ID}/resourceGroups/{rg} not found", 3)
        print(json.dumps(state["vms"][key]))
        return

    if argv[:2] == ["vm", "start"]:
        rg = flag(argv, "--resource-group", "-g")
        name = flag(argv, "--name", "-n")
        key = f"{rg}/{name}"
        if key not in state["vms"]:
            die(f"(ResourceNotFound) VM {name} not found", 3)
        state["vms"][key]["powerState"] = "VM running"
        state["vms"][key]["publicIps"] = FAKE_IP
        save(state)
        print("{}")
        return

    if argv[:2] == ["vm", "deallocate"]:
        rg = flag(argv, "--resource-group", "-g")
        name = flag(argv, "--name", "-n")
        key = f"{rg}/{name}"
        if key not in state["vms"]:
            die(f"(ResourceNotFound) VM {name} not found", 3)
        state["vms"][key]["powerState"] = "VM deallocated"
        state["vms"][key]["publicIps"] = ""
        save(state)
        print("{}")
        return

    if argv[:2] == ["vm", "delete"]:
        rg = flag(argv, "--resource-group", "-g")
        name = flag(argv, "--name", "-n")
        key = f"{rg}/{name}"
        if key not in state["vms"]:
            die(f"(ResourceNotFound) VM {name} not found", 3)
        del state["vms"][key]
        save(state)
        print("{}")
        return

    if argv[:2] == ["vm", "auto-shutdown"]:
        rg = flag(argv, "--resource-group", "-g")
        name = flag(argv, "--name", "-n")
        hhmm = flag(argv, "--time")
        state["autoshutdown"][f"{rg}/{name}"] = {"time": hhmm}
        save(state)
        print(json.dumps({"time": hhmm}))
        return

    if argv[:1] == ["network"] and len(argv) >= 3 and argv[2] == "delete":
        kind = argv[1]
        rg = flag(argv, "--resource-group", "-g")
        name = flag(argv, "--name", "-n")
        bucket = {"nic": "nics", "public-ip": "ips", "nsg": "nsgs", "vnet": "vnets"}.get(kind)
        key = f"{rg}/{name}"
        if not bucket or key not in state[bucket]:
            die(f"(ResourceNotFound) {kind} {name} not found", 3)
        del state[bucket][key]
        save(state)
        print("{}")
        return

    die(f"fake az: unsupported command: {' '.join(argv)}")


if __name__ == "__main__":
    main()
'''

FAKE_SSH = r'''
import json, os, sys

with open(os.environ["FAKESSH_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"argv": sys.argv[1:]}) + "\n")
out = os.environ.get("FAKESSH_STDOUT", "")
if out:
    sys.stdout.write(out)
err = os.environ.get("FAKESSH_STDERR", "")
if err:
    sys.stderr.write(err)
sys.exit(int(os.environ.get("FAKESSH_EXIT", "0")))
'''

FAKE_RSYNC = r'''
import json, os, sys

with open(os.environ["FAKERSYNC_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"argv": sys.argv[1:]}) + "\n")
sys.exit(int(os.environ.get("FAKERSYNC_EXIT", "0")))
'''

FAKE_NOTIFIER = r'''
import json, os, sys

with open(os.environ["FAKENOTIFY_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"argv": sys.argv[1:]}) + "\n")
'''


def write_exe(folder: str, name: str, body: str) -> str:
    path = os.path.join(folder, name)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(f"#!{sys.executable}\n" + body.lstrip())
    os.chmod(path, stat.S_IRWXU)
    return path


def make_env(tmp: str, *, usage: dict | None = None, extra_env: dict | None = None) -> dict:
    home_dir = os.path.join(tmp, "home")
    fakebin = os.path.join(tmp, "fakebin")
    os.makedirs(os.path.join(home_dir, ".ssh"), exist_ok=True)
    os.makedirs(fakebin, exist_ok=True)
    key_path = os.path.join(home_dir, ".ssh", "id_ed25519")
    with open(key_path, "w", encoding="utf-8") as fh:
        fh.write("PRIVATE-FAKE-KEY\n")
    with open(key_path + ".pub", "w", encoding="utf-8") as fh:
        fh.write("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFakeKeyForHarnessComputeTest harness@test\n")

    az = write_exe(fakebin, "az", FAKE_AZ)
    ssh = write_exe(fakebin, "ssh", FAKE_SSH)
    rsync = write_exe(fakebin, "rsync", FAKE_RSYNC)
    write_exe(fakebin, "terminal-notifier", FAKE_NOTIFIER)

    state_path = os.path.join(tmp, "az_state.json")
    init_state = {
        "groups": {},
        "disks": {},
        "vms": {},
        "nics": {},
        "ips": {},
        "nsgs": {},
        "vnets": {},
        "autoshutdown": {},
        "usage": usage if usage is not None else {"japanwest": OSAKA_USAGE_DEFAULT},
        "fail": {},
    }
    with open(state_path, "w", encoding="utf-8") as fh:
        json.dump(init_state, fh, indent=2)

    env = {
        "HOME": home_dir,
        "PATH": fakebin + os.pathsep + os.environ.get("PATH", ""),
        "HARNESS_AZ": az,
        "HARNESS_SSH": ssh,
        "HARNESS_RSYNC": rsync,
        "HARNESS_COMPUTE_SSH_KEY": key_path,
        "FAKEAZ_STATE": state_path,
        "FAKEAZ_LOG": os.path.join(tmp, "az.log"),
        "FAKESSH_LOG": os.path.join(tmp, "ssh.log"),
        "FAKERSYNC_LOG": os.path.join(tmp, "rsync.log"),
        "FAKENOTIFY_LOG": os.path.join(tmp, "notify.log"),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    if extra_env:
        env.update(extra_env)
    return env


def read_jsonl(path: str) -> list[dict]:
    if not os.path.isfile(path):
        return []
    with open(path, encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def run_compute(args: list[str], env: dict, cwd: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, TOOL, *args],
        cwd=cwd or tempfile.gettempdir(),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdin=subprocess.DEVNULL,
    )
