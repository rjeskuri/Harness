"""Shared cloud compute configuration, state layout, machine-wide lock and VM rate table.

Every Harness-registered repository shares one compute state folder under
`~/.claude/harness/compute/` serialized by `compute.lock` (fcntl.flock). Defaults target
Osaka (`japanwest`, Zone 3, `Standard_E4as_v5`: 4 vCPU / 32 GB RAM) to sit on a separate
Azure regional quota from `japaneast`, with clean settings/CLI overrides if the account is
upgraded to Pay-As-You-Go (e.g., `Standard_E8as_v5` 8 vCPU / 64 GB RAM).

Standard library only; works with Python 3.9 or newer.
"""
from __future__ import annotations

from contextlib import contextmanager
import datetime as dt
import fcntl
import os
import re
import time

from harness_lib.cli import Problem
from harness_lib.settings import setting, settings_env
from harness_lib.text import harness_home, home, now_iso, parse_iso, read_json, write_json

DEFAULT_LOCATION = "japanwest"
DEFAULT_OSAKA_ZONE = "3"
DEFAULT_SIZE = "Standard_E4as_v5"
DEFAULT_RG = "harness-compute"
DEFAULT_VM = "harness-compute"
DEFAULT_DISK_GB = 128
DEFAULT_DISK_SKU = "StandardSSD_LRS"
DEFAULT_PRIORITY = "Regular"
DEFAULT_AUTOSHUTDOWN_JST = "0200"
DEFAULT_REMOTE_USER = "harness"
DEFAULT_DATA_MOUNT = "/data"
DEFAULT_SSH_KEY = "~/.ssh/id_ed25519"

VALID_PRIORITIES = ("Regular", "Spot")
VALID_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,62}$")
HHMM_RE = re.compile(r"^([01]\d|2[0-3])([0-5]\d)$")

# Known Azure Linux Pay-As-You-Go rates (USD/hr, Japan East/West retail estimates) and
# quota family names from `az vm list-usage`.
VM_SPECS = {
    "Standard_B2s": {"vcpus": 2, "ram_gb": 4, "family": "standardBSFamily", "regular": 0.055, "spot": 0.015},
    "Standard_B2ms": {"vcpus": 2, "ram_gb": 8, "family": "standardBSFamily", "regular": 0.110, "spot": 0.025},
    "Standard_D4as_v5": {"vcpus": 4, "ram_gb": 16, "family": "standardDASv5Family", "regular": 0.224, "spot": 0.045},
    "Standard_D4s_v5": {"vcpus": 4, "ram_gb": 16, "family": "standardDSv5Family", "regular": 0.248, "spot": 0.050},
    "Standard_D8as_v5": {"vcpus": 8, "ram_gb": 32, "family": "standardDASv5Family", "regular": 0.448, "spot": 0.090},
    "Standard_D8s_v5": {"vcpus": 8, "ram_gb": 32, "family": "standardDSv5Family", "regular": 0.496, "spot": 0.100},
    "Standard_E4as_v5": {"vcpus": 4, "ram_gb": 32, "family": "standardEASv5Family", "regular": 0.290, "spot": 0.050},
    "Standard_E4as_v6": {"vcpus": 4, "ram_gb": 32, "family": "standardEav6Family", "regular": 0.300, "spot": 0.055},
    "Standard_E4as_v7": {"vcpus": 4, "ram_gb": 32, "family": "standardEasv7Family", "regular": 0.310, "spot": 0.060},
    "Standard_E4s_v5": {"vcpus": 4, "ram_gb": 32, "family": "standardESv5Family", "regular": 0.304, "spot": 0.055},
    "Standard_E4s_v6": {"vcpus": 4, "ram_gb": 32, "family": "standardEsv6Family", "regular": 0.315, "spot": 0.060},
    "Standard_E4s_v7": {"vcpus": 4, "ram_gb": 32, "family": "standardEsv7Family", "regular": 0.320, "spot": 0.060},
    "Standard_E8as_v5": {"vcpus": 8, "ram_gb": 64, "family": "standardEASv5Family", "regular": 0.548, "spot": 0.110},
    "Standard_E8s_v5": {"vcpus": 8, "ram_gb": 64, "family": "standardESv5Family", "regular": 0.608, "spot": 0.120},
    "Standard_E16as_v5": {"vcpus": 16, "ram_gb": 128, "family": "standardEASv5Family", "regular": 1.096, "spot": 0.220},
}

DISK_USD_PER_GB_MONTH = {
    "StandardSSD_LRS": 0.085,
    "Premium_LRS": 0.150,
    "Standard_LRS": 0.050,
}


# --------------------------------------------------------------- paths & time
def compute_dir(*parts):
    """~/.claude/harness/compute/<parts>."""
    return harness_home("compute", *parts)


def config_path():
    return compute_dir("config.json")


def state_path():
    return compute_dir("state.json")


def ledger_path():
    return compute_dir("ledger.jsonl")


def budget_path():
    return compute_dir("budget.json")


def leases_dir(*parts):
    return compute_dir("leases", *parts)


def hold_path():
    return compute_dir("hold.json")


def now_utc():
    """Current aware UTC datetime, or HARNESS_NOW when set (offline tests)."""
    raw = os.environ.get("HARNESS_NOW")
    if raw:
        parsed = parse_iso(raw)
        if parsed is not None:
            return parsed
    return dt.datetime.now(dt.timezone.utc)


def now_utc_iso():
    return now_utc().strftime("%Y-%m-%dT%H:%M:%SZ")


# --------------------------------------------------------------- lock & state
@contextmanager
def compute_lock(timeout=10.0):
    """Machine-wide exclusive lock across every repository touching shared compute state."""
    path = compute_dir("compute.lock")
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fh = open(path, "a", encoding="utf-8")
    except OSError as err:
        raise Problem(f"cannot open compute lock {path}: {err}") from None
    with fh:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise Problem(f"timed out waiting for compute lock {path}") from None
                time.sleep(0.05)
            except OSError as err:
                raise Problem(f"cannot lock {path}: {err}") from None
        yield


def load_state():
    data = read_json(state_path())
    return data if isinstance(data, dict) else {}


def save_state(state):
    try:
        write_json(state_path(), state, prefix=".compute-state-")
    except OSError as err:
        raise Problem(f"cannot write compute state: {err}") from None


# --------------------------------------------------------------- specs & config
def vm_spec(size):
    """Return {vcpus, ram_gb, family, regular, spot} for an Azure VM size name."""
    if size in VM_SPECS:
        return dict(VM_SPECS[size])
    match = re.match(r"^Standard_([A-Za-z]+)(\d+)(?:-\d+)?([a-z]*)(?:_(v\d+))?$", size)
    if not match:
        raise Problem(f"unrecognized Azure VM size: {size!r}")
    series, digits, suffix, ver = match.groups()
    vcpus = int(digits)
    # Reasonable memory-per-vCPU fallback by Azure series letter.
    mult = 8 if series.upper().startswith("E") else 4 if series.upper().startswith("D") else 2
    family = f"standard{series.upper()}{suffix.upper()}{ver or ''}Family"
    rate = round(vcpus * (0.075 if mult == 8 else 0.058), 3)
    return {"vcpus": vcpus, "ram_gb": vcpus * mult, "family": family, "regular": rate, "spot": round(rate * 0.2, 3)}


def hourly_rate(size, priority="Regular", *, custom_rate=None):
    if custom_rate is not None:
        return float(custom_rate)
    spec = vm_spec(size)
    return float(spec["spot"] if priority == "Spot" else spec["regular"])


def disk_hourly_rate(disk_gb, disk_sku=DEFAULT_DISK_SKU):
    monthly = float(disk_gb) * DISK_USD_PER_GB_MONTH.get(disk_sku, 0.085)
    return monthly / 730.0


def jst_hhmm_to_utc(hhmm):
    """Convert a JST HHMM string (e.g. '0200') to UTC HHMM ('1700') for az vm auto-shutdown."""
    m = HHMM_RE.match(str(hhmm).strip())
    if not m:
        raise Problem(f"invalid auto-shutdown time {hhmm!r}: expected HHMM (0000-2359)")
    hour, minute = int(m.group(1)), int(m.group(2))
    utc_hour = (hour - 9) % 24
    return f"{utc_hour:02d}{minute:02d}"


def _positive_int(raw, name):
    try:
        val = int(str(raw).strip())
    except ValueError:
        raise Problem(f"{name} must be a positive integer, not {raw!r}") from None
    if val <= 0:
        raise Problem(f"{name} must be a positive integer, not {raw!r}")
    return val


def _valid_name(value, label):
    if not VALID_NAME_RE.match(value):
        raise Problem(f"invalid {label} {value!r}: use letters, digits, '-' or '_'")
    return value


def _setting_allow_empty(name, file_env):
    """Like setting(), but distinguishes an explicit empty string from unset."""
    if name in os.environ:
        return os.environ[name].strip(), True
    if name in file_env and isinstance(file_env[name], (str, int, float)) and not isinstance(file_env[name], bool):
        return str(file_env[name]).strip(), True
    return None, False


def load_config(overrides=None):
    """Resolve compute configuration: CLI overrides > env > ~/.claude/settings.json > config.json > defaults."""
    overrides = {k: v for k, v in (overrides or {}).items() if v is not None}
    saved = read_json(config_path())
    saved = saved if isinstance(saved, dict) else {}
    user_env = settings_env(home(), ("settings.json",))

    def pick(key, env_name, default):
        if key in overrides:
            return overrides[key]
        val = setting(env_name, user_env)
        if val is not None:
            return val
        if key in saved and saved[key] not in (None, ""):
            return saved[key]
        return default

    location = _valid_name(str(pick("location", "HARNESS_COMPUTE_LOCATION", DEFAULT_LOCATION)), "location")
    size = str(pick("size", "HARNESS_COMPUTE_SIZE", DEFAULT_SIZE)).strip()
    vm_spec(size)  # validate size format early

    if "zone" in overrides:
        zone = str(overrides["zone"]).strip()
    else:
        z_val, z_set = _setting_allow_empty("HARNESS_COMPUTE_ZONE", user_env)
        if z_set:
            zone = z_val
        elif "zone" in saved and saved["zone"] is not None:
            zone = str(saved["zone"]).strip()
        else:
            zone = DEFAULT_OSAKA_ZONE if location.lower() == DEFAULT_LOCATION else ""

    priority = str(pick("priority", "HARNESS_COMPUTE_PRIORITY", DEFAULT_PRIORITY)).strip()
    if priority.lower() == "regular":
        priority = "Regular"
    elif priority.lower() == "spot":
        priority = "Spot"
    else:
        raise Problem(f"HARNESS_COMPUTE_PRIORITY must be Regular or Spot, not {priority!r}")

    resource_group = _valid_name(str(pick("resource_group", "HARNESS_COMPUTE_RG", DEFAULT_RG)), "resource group")
    vm_name = _valid_name(str(pick("vm_name", "HARNESS_COMPUTE_VM", DEFAULT_VM)), "VM name")
    disk_gb = _positive_int(pick("disk_gb", "HARNESS_COMPUTE_DISK_GB", DEFAULT_DISK_GB), "disk_gb")
    disk_sku = str(pick("disk_sku", "HARNESS_COMPUTE_DISK_SKU", DEFAULT_DISK_SKU)).strip()
    autoshutdown_jst = str(pick("autoshutdown_jst", "HARNESS_COMPUTE_AUTOSHUTDOWN", DEFAULT_AUTOSHUTDOWN_JST)).strip()
    if autoshutdown_jst.lower() in ("off", "none", ""):
        autoshutdown_jst = ""
        autoshutdown_utc = ""
    else:
        autoshutdown_utc = jst_hhmm_to_utc(autoshutdown_jst)

    ssh_key = os.path.expanduser(str(pick("ssh_key", "HARNESS_COMPUTE_SSH_KEY", DEFAULT_SSH_KEY)))
    remote_user = _valid_name(str(pick("remote_user", "HARNESS_COMPUTE_USER", DEFAULT_REMOTE_USER)), "remote user")
    data_mount = str(pick("data_mount", "HARNESS_COMPUTE_DATA_MOUNT", DEFAULT_DATA_MOUNT)).strip()
    if not data_mount.startswith("/") or any(c.isspace() for c in data_mount):
        raise Problem(f"invalid data_mount {data_mount!r}: must be an absolute path without spaces")

    return {
        "location": location,
        "zone": zone,
        "size": size,
        "priority": priority,
        "resource_group": resource_group,
        "vm_name": vm_name,
        "disk_gb": disk_gb,
        "disk_sku": disk_sku,
        "autoshutdown_jst": autoshutdown_jst,
        "autoshutdown_utc": autoshutdown_utc,
        "ssh_key": ssh_key,
        "remote_user": remote_user,
        "data_mount": data_mount,
        "updated_at": now_iso(),
    }
